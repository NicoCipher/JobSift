import assert from "node:assert/strict";
import test from "node:test";
import { captureVisibleOpeningHrefs, rootSelector, rowSelector } from "./dom_capture.mjs";

const url = "https://fixture-board.breezy.hr/";
const path = "/p/ab0000000001-listed";
const alternative = "/p/ab0000000002-listed";
function node({href, blocked = false, box = true, parentElement = null, style = {}} = {}) {
  return {parentElement, style, closest: () => blocked, getClientRects: () => box ? [{}] : [],
    getAttribute: name => name === "href" ? href : null};
}
function snapshot(links, overrides = {}) {
  const {heading = {...node(), textContent: "Our Openings"}, multiple = false, ...rest} = overrides;
  const root = {querySelectorAll(selector) {
    if (selector === "h1") return [heading];
    assert.equal(selector, rowSelector);
    return links;
  }};
  return {
    URL:url, baseURI:url, readyState:"complete",
    defaultView:{getComputedStyle: x => ({visibility:"visible", opacity:"1", ...x.style})},
    querySelectorAll(selector) {
      assert.equal(selector, rootSelector);
      return multiple ? [root, root] : [root];
    },
    ...rest,
  };
}
test("collects distinct exact visible rows without following or returning other links", () => {
  assert.deepEqual(captureVisibleOpeningHrefs(snapshot([
    node({href:path}), node({href:url.slice(0,-1)+path}), node({href:alternative}),
    node({href:"https://other.breezy.hr"+path}), node({href:path+"/apply"}),
    node({href:path+"?q=1"}), node({href:"//fixture-board.breezy.hr"+path}),
  ]), url), [path, alternative]);
});
test("hidden, no-layout, and ancestor-hidden rows cannot corroborate a listing", () => {
  const faded = node({style:{opacity:"0"}});
  assert.equal(captureVisibleOpeningHrefs(snapshot([
    node({href:path, blocked:true}), node({href:path, box:false}),
    node({href:path, parentElement:faded}), node({href:path, style:{visibility:"hidden"}}),
  ]), url), null);
});
test("unrecognized, partial or irregular roots cannot corroborate a listing", () => {
  const rows = [node({href:path})];
  for (const override of [
    {URL:url+"json"}, {baseURI:"https://example.invalid/"}, {readyState:"interactive"},
    {multiple:true}, {heading:{...node(),textContent:"Something else"}},
    {heading:{...node({blocked:true}),textContent:"Our Openings"}},
  ]) assert.equal(captureVisibleOpeningHrefs(snapshot(rows, override), url), null);
  assert.equal(captureVisibleOpeningHrefs(snapshot(Array(1501).fill(rows[0])), url), null);
});
