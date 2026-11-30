#!/usr/bin/env node

import assert from "node:assert/strict";
import fs from "node:fs";
import vm from "node:vm";
import { analyzeTitle, computeCoverage } from "./normalizer.js";

const manifest = JSON.parse(fs.readFileSync(new URL("./manifest.json", import.meta.url), "utf8"));
const rules = JSON.parse(fs.readFileSync(new URL("./rules.json", import.meta.url), "utf8"));
const contentSource = fs.readFileSync(new URL("./content.js", import.meta.url), "utf8");
const command = manifest.commands["search-selected-text"];
assert.equal(manifest.version, "2.14");
assert.equal(command.suggested_key.mac, "Command+Shift+L");
assert.equal(command.suggested_key.default, undefined);
const supportedSites = [
  "enterjoy", "tcafe21", "pastebin.com", "chating.wiki", "lamu.club",
];
for (const site of supportedSites) {
  assert.ok(manifest.content_scripts[0].include_globs.some((glob) => glob.includes(site)));
}
assert.match(contentSource, /createElement\("dialog"\)/);
assert.match(contentSource, /\.showModal\(\)/);
assert.match(contentSource, /\.group-material-copy > strong/);
assert.match(contentSource, /\.cw-board-item__title > strong/);
assert.match(contentSource, /\.at-content > \.view-wrap > h1/);
assert.deepEqual(rules[0].action.requestHeaders.map((item) => item.header), ["Referer"]);

const listeners = { messages: [] };
class MockElement {
  closest() { return null; }
}
const contentContext = {
  console,
  Element: MockElement,
  Map,
  Promise,
  window: {
    location: { hostname: "chating.wiki" },
    getSelection() {
      return { isCollapsed: true, containsNode: () => false, toString: () => "" };
    },
  },
  document: {
    querySelectorAll: () => [],
    addEventListener(type, listener) {
      listeners[type] = listener;
    },
    createElement() {
      throw new Error("modal creation should be mocked before use");
    },
    body: { appendChild() {} },
    documentElement: { appendChild() {} },
  },
  chrome: {
    storage: { onChanged: { addListener() {} } },
    runtime: {
      lastError: null,
      onMessage: { addListener(listener) { listeners.messages.push(listener); } },
      sendMessage() {},
    },
  },
  setInterval() {},
};
vm.runInNewContext(
  contentSource,
  contentContext,
);

assert.equal(
  contentContext.normalizeSiteTitleText(
    { matches: (selector) => selector === ".group-material-copy > strong" },
    "철혈로정복하다+1-734+완.txt",
  ),
  "철혈로정복하다 1-734 완.txt",
);
assert.equal(
  contentContext.normalizeSiteTitleText({ matches: () => false }, "C++ 개발자 1-10.txt"),
  "C++ 개발자 1-10.txt",
);

const lamuWorkTitle = "시간을 되돌린 기사";
const lamuSearchText = `${lamuWorkTitle} 1-250화 [완결]`;
const fileDetails = "[개별 회차 및 병합 파일, 파일형식: TXT, HTML, EPUB]";
const truncatedFileDetails = "[개별 회차 및 병합 파일, 파일형식: TXT, H…";
const lamuHeading = `${lamuSearchText} ${fileDetails}`;
const headingElement = {
  matches: () => false,
  cloneNode: () => ({ textContent: lamuHeading, querySelectorAll: () => [] }),
};
assert.equal(contentContext.getCleanTitle(headingElement), lamuHeading);
contentContext.window.location.hostname = "lamu.club";
const cleanedHeading = contentContext.getCleanTitle(headingElement);
assert.equal(cleanedHeading, lamuSearchText);
const { readableTitle, complete, effectiveMax, unit } = analyzeTitle(cleanedHeading);
assert.deepEqual({ readableTitle, complete, effectiveMax, unit }, {
  readableTitle: lamuWorkTitle, complete: true, effectiveMax: 250, unit: "화",
});
for (const suffix of [
  truncatedFileDetails,
  "[개별 회차 및 병합 파일, 파일형식: TXT, HTML, EP…",
  "[개별 회차 및 병합 파일, 파일형식: TXT, HTML, …",
  "[개별 회차 및 병합 파일, 파일형식: TXT, H...",
  "[개별 회차 및 병합 파일, 파일형…",
  "[개별 회차 및 병합 파일, 파일 형식: .PDF / ZIP]",
]) {
  const title = `${lamuSearchText} ${suffix}`;
  assert.equal(contentContext.getCleanTitle({
    ...headingElement,
    cloneNode: () => ({ textContent: title, querySelectorAll: () => [] }),
  }), lamuSearchText);
}
for (const title of [
  "시간을 되돌린 기사 [부제: 첫 번째 모험]",
  "시간을 되돌린 기사 [부제: 첫 번째 모험…",
  "시간을 되돌린 기사 [개별 회차 및 병합 파일, 특별판…",
  "시간을 되돌린 기사 [개별 회차 및 병합 파일, 파일형식: TXT",
  `${lamuWorkTitle} ${fileDetails} [외전]`,
  truncatedFileDetails,
]) {
  assert.equal(contentContext.normalizeSiteTitleText(null, title), title);
}
contentContext.window.location.hostname = "chating.wiki";
assert.equal(
  contentContext.normalizeSiteTitleText(null, `${lamuSearchText} ${truncatedFileDetails}`),
  `${lamuSearchText} ${truncatedFileDetails}`,
);

let tooltipAttribute = null;
let tooltipAppended = null;
const tooltipMock = {
  className: "",
  style: {},
  popoverOpen: false,
  setAttribute(name, value) { tooltipAttribute = [name, value]; },
  removeAttribute() {},
  showPopover() { this.popoverOpen = true; },
  hidePopover() { this.popoverOpen = false; },
  matches(selector) { return selector === ":popover-open" && this.popoverOpen; },
};
contentContext.document.createElement = () => tooltipMock;
contentContext.document.documentElement.appendChild = (element) => {
  tooltipAppended = element;
};
const tooltip = contentContext.getSharedTooltip();
contentContext.showSharedTooltip({
  getBoundingClientRect: () => ({ left: 120, bottom: 80 }),
}, tooltip);
assert.deepEqual(tooltipAttribute, ["popover", "manual"]);
assert.equal(tooltipAppended, tooltipMock);
assert.equal(tooltip.style.left, "120px");
assert.equal(tooltip.style.top, "85px");
assert.equal(tooltip.popoverOpen, true);
contentContext.hideSharedTooltip(tooltip);
assert.equal(tooltip.popoverOpen, false);
assert.equal(tooltip.style.display, "none");

const realRequestWebStats = contentContext.requestWebStats;
const modal = {
  root: { style: {} },
  closeBtn: { focus() {} },
  queryEl: { textContent: "" },
  resultsEl: { innerHTML: "" },
  webStatsWrap: { style: {} },
  webStatsEl: { innerHTML: "" },
};
let webStatsRequest = "";
let localSearchRequest = "";
let renderedWebStats = null;
contentContext.getSelectionSearchModal = () => modal;
contentContext.requestSearch = (query) => {
  localSearchRequest = query;
  return Promise.resolve({ results: [] });
};
contentContext.requestWebStats = (query, onUpdate) => {
  webStatsRequest = query;
  const response = {
    query: { title: query },
    results: [{
      platform: "카카오",
      status: "ok",
      metrics: [
        { label: "조회", value: "1.2만" },
        { label: "추천", value: "37" },
      ],
    }],
  };
  onUpdate(response);
  return Promise.resolve(response);
};
contentContext.renderTooltip = () => {};
contentContext.renderWebStatsTooltip = (_target, response) => {
  renderedWebStats = response;
};
contentContext.showSelectionSearch("  메타   제목  ", { includeWebStats: true });
await Promise.resolve();
await Promise.resolve();
assert.equal(webStatsRequest, "메타 제목");
assert.equal(modal.webStatsWrap.style.display, "block");
assert.equal(renderedWebStats.results[0].metrics[0].label, "조회");
assert.equal(renderedWebStats.results[0].metrics[1].label, "추천");

contentContext.window.location.hostname = "lamu.club";
for (const listener of listeners.messages) {
  listener({ action: "showContextSearch", query: `${lamuSearchText} ${truncatedFileDetails}` }, {}, () => {});
}
assert.equal(localSearchRequest, lamuSearchText);
assert.equal(webStatsRequest, lamuSearchText);
contentContext.window.location.hostname = "chating.wiki";

const reportedTitle = "사천당가의 시비로 살아남기 1-535 3차 외전 완결";
let contextSearchResponse = null;
webStatsRequest = "";
for (const listener of listeners.messages) {
  listener({ action: "showContextSearch", query: reportedTitle }, {}, (value) => {
    contextSearchResponse = value;
  });
}
assert.equal(contextSearchResponse && contextSearchResponse.ok, true);
assert.equal(modal.queryEl.textContent, reportedTitle);
assert.equal(modal.webStatsWrap.style.display, "block");
assert.equal(webStatsRequest, reportedTitle);
assert.equal(renderedWebStats.results[0].platform, "카카오");

contentContext.window.getSelection = () => ({
  isCollapsed: false,
  containsNode: () => true,
  toString: () => reportedTitle,
});
webStatsRequest = "";
listeners.contextmenu({
  target: new MockElement(),
  metaKey: true,
  preventDefault() {},
  stopPropagation() {},
});
assert.equal(webStatsRequest, reportedTitle);
assert.equal(modal.webStatsWrap.style.display, "block");

contentContext.requestWebStats = realRequestWebStats;
const pendingWebCallbacks = new Map();
contentContext.chrome.runtime.sendMessage = (request, callback) => {
  if (request.action === "lookupWebStatPlatform") {
    pendingWebCallbacks.set(request.platform, callback);
  }
};
const progressiveResults = [];
const completedWebStats = contentContext.requestWebStats("독립 조회", (response) => {
  progressiveResults.push(response.results.map((item) => item.status));
});
assert.deepEqual([...pendingWebCallbacks.keys()], ["네이버", "카카오", "노벨피아"]);
pendingWebCallbacks.get("네이버")({
  query: { title: "독립 조회" },
  result: { platform: "네이버", status: "ok", metrics: [{ label: "별점", value: "9" }] },
});
await Promise.resolve();
await Promise.resolve();
assert.deepEqual(Array.from(progressiveResults.at(-1)), ["ok", "pending", "pending"]);
contentContext.chrome.runtime.lastError = { message: "Kakao failed" };
pendingWebCallbacks.get("카카오")(undefined);
contentContext.chrome.runtime.lastError = null;
pendingWebCallbacks.get("노벨피아")({
  query: { title: "독립 조회" },
  result: { platform: "노벨피아", status: "ok", metrics: [{ label: "조회", value: "100" }] },
});
const finalWebStats = await completedWebStats;
assert.deepEqual(Array.from(finalWebStats.results, (item) => item.status), ["ok", "error", "ok"]);

pendingWebCallbacks.clear();
contentContext.chrome.runtime.sendMessage = (request, callback) => {
  if (request.platform === "카카오") throw new Error("message send failed");
  pendingWebCallbacks.set(request.platform, callback);
};
const isolatedFailure = contentContext.requestWebStats("전송 예외");
pendingWebCallbacks.get("네이버")({
  query: { title: "전송 예외" },
  result: { platform: "네이버", status: "ok", metrics: [] },
});
pendingWebCallbacks.get("노벨피아")({
  query: { title: "전송 예외" },
  result: { platform: "노벨피아", status: "not_found", metrics: [] },
});
assert.deepEqual(Array.from((await isolatedFailure).results, (item) => item.status),
  ["ok", "error", "not_found"]);

let shownQuery = "";
let shownOptions = null;
contentContext.showSelectionSearch = (query, options) => {
  shownQuery = query;
  shownOptions = options;
};
contentContext.window.getSelection = () => ({
  isCollapsed: false,
  containsNode: () => true,
  toString: () => "  선택한   제목  ",
});
let shortcutResponse = null;
for (const listener of listeners.messages) {
  listener({ action: "showShortcutSelectionSearch" }, {}, (value) => { shortcutResponse = value; });
}
assert.equal(shortcutResponse && shortcutResponse.ok, true);
assert.equal(shownQuery, "선택한 제목");
assert.equal(shownOptions && shownOptions.includeWebStats, true);

contextSearchResponse = null;
for (const listener of listeners.messages) {
  listener({ action: "showContextSearch", query: reportedTitle }, {}, (value) => {
    contextSearchResponse = value;
  });
}
assert.equal(contextSearchResponse && contextSearchResponse.ok, true);
assert.equal(shownQuery, reportedTitle);
assert.equal(shownOptions && shownOptions.includeWebStats, true);

let contextMenuPrevented = false;
let contextMenuStopped = false;
listeners.contextmenu({
  target: new MockElement(),
  metaKey: true,
  preventDefault() { contextMenuPrevented = true; },
  stopPropagation() { contextMenuStopped = true; },
});
assert.equal(contextMenuPrevented, true);
assert.equal(contextMenuStopped, true);
assert.equal(shownQuery, "선택한 제목");
assert.equal(shownOptions && shownOptions.includeWebStats, true);

let createdMenu = null;
let backgroundMessageListener = null;
let commandListener = null;
let sentMessage = null;
globalThis.chrome = {
  runtime: {
    lastError: null,
    onInstalled: { addListener() {} },
    onStartup: { addListener() {} },
    onMessage: { addListener(listener) { backgroundMessageListener = listener; } },
  },
  contextMenus: {
    remove(_id, callback) { callback(); },
    create(properties, callback) { createdMenu = properties; callback(); },
    onClicked: { addListener() {} },
  },
  commands: {
    onCommand: { addListener(listener) { commandListener = listener; } },
  },
  tabs: {
    sendMessage(id, message, callback) {
      sentMessage = { id, message };
      callback();
    },
    query(_query, callback) { callback([]); },
  },
  storage: { onChanged: { addListener() {} } },
};
await import(`./background.js?context-search-check=${Date.now()}`);
assert.equal(createdMenu.title, "이 제목으로 중복 확인");
assert.ok(createdMenu.documentUrlPatterns.includes("*://chating.wiki/*"));
assert.ok(createdMenu.documentUrlPatterns.includes("*://*.chating.wiki/*"));
assert.ok(createdMenu.documentUrlPatterns.includes("*://lamu.club/*"));
assert.ok(createdMenu.documentUrlPatterns.includes("*://*.lamu.club/*"));
assert.equal(typeof commandListener, "function");
commandListener("search-selected-text", { id: 42 });
assert.deepEqual(sentMessage, {
  id: 42,
  message: { action: "showShortcutSelectionSearch" },
});

let kakaoSearchCategory = "";
globalThis.fetch = async (url) => {
  const target = new URL(url);
  if (target.pathname.endsWith("/search/series")) {
    kakaoSearchCategory = target.searchParams.get("category_uid");
    return { ok: true, text: async () => JSON.stringify({ result: { list: [{
      series_id: 123, title: "카카오 검증", service_property: { view_count: 1000 },
    }] } }) };
  }
  if (target.pathname.endsWith("/content/overview")) {
    return { ok: true, text: async () => JSON.stringify({ result: { content: {
      title: "카카오 검증", service_property: { viewCount: 1000, ratingAverage: 9 },
    } } }) };
  }
  throw new Error(`Unexpected URL: ${url}`);
};
const kakaoResponse = await new Promise((resolve) => {
  backgroundMessageListener({ action: "lookupWebStatPlatform", platform: "카카오", query: "카카오 검증" }, {}, resolve);
});
assert.equal(kakaoSearchCategory, "11");
assert.equal(kakaoResponse.result.status, "ok");
assert.equal(kakaoResponse.result.metrics[0].value, "1,000");

// Mixed owned units: an owned 10권 answers a 10권 query even beside a 1-300화 TXT.
assert.equal(computeCoverage(
  [{ matchType: "exact", effectiveMax: 300, unit: "화" }, { matchType: "exact", effectiveMax: 10, unit: "권" }],
  { effectiveMax: 10, unit: "권" },
).reason, "covered");

console.log(`context search check ok: sites=${supportedSites.length} shortcut=Command+Shift+L`);
