// Validation only: no navigation, HTTP, inventory, or publication abilities.
// The caller still needs to verify origin/status/redirect/age and the board.
export const rootSelector = "div.container.positions";
export const rowSelector =
  ".positions-container ul.positions > li.position > ul.position-wrap > li.position-details > a[href]";
const hiddenSelector = "[hidden],[aria-hidden='true'],[inert],details:not([open]),template,noscript";

export function captureVisibleOpeningHrefs(document, expectedRootUrl) {
  if (
    !/^https:\/\/[a-z0-9](?:[a-z0-9-]{0,62})\.breezy\.hr\/$/.test(expectedRootUrl) ||
    document.URL !== expectedRootUrl ||
    document.baseURI !== expectedRootUrl ||
    document.readyState !== "complete" ||
    !document.defaultView
  ) return null;

  const roots = document.querySelectorAll(rootSelector);
  if (roots.length !== 1) return null;
  const [root] = roots;
  const headings = root.querySelectorAll("h1");
  if (headings.length !== 1 || headings[0].textContent.trim() !== "Our Openings") return null;
  const visible = (node) => {
    if (node.closest(hiddenSelector) || !node.getClientRects().length) return false;
    // Inherited visibility and ancestor opacity can hide a box with a client rect.
    let ancestor = node;
    for (let steps = 0; ancestor; ancestor = ancestor.parentElement, steps += 1) {
      if (steps >= 32) return false;
      const style = document.defaultView.getComputedStyle(ancestor);
      if (style.display === "none" || style.visibility !== "visible" ||
          style.contentVisibility === "hidden" || Number(style.opacity) === 0) return false;
    }
    return true;
  };
  if (!visible(headings[0])) return null;
  const rows = root.querySelectorAll(rowSelector);
  if (rows.length < 1 || rows.length > 1500) return null;
  const paths = new Set();
  const origin = expectedRootUrl.slice(0, -1);
  for (const anchor of rows) {
    if (!visible(anchor)) continue;
    const href = anchor.getAttribute("href");
    if (typeof href !== "string" || href.length > 270) continue;
    const path = href.startsWith(origin) ? href.slice(origin.length) : href;
    if (/^\/p\/[a-f0-9]{10,32}(?:-[a-z0-9][a-z0-9-]{0,159})?$/.test(path)) paths.add(path);
  }
  return paths.size ? [...paths].sort() : null;
}
