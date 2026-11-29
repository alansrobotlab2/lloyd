import { describe, expect, it } from "vitest";

import { activityLabel, browserPageLabel, hasSessionTitle, sessionLabel } from "./sessionLabel";

// The fallback chain has to be identical on every surface (chat history,
// chat header, dashboard, Inner Voice picker), which is why it is one
// function — and why it is the first thing in web/ with a test.
describe("sessionLabel", () => {
  it("prefers the title, then the preview, then the id", () => {
    expect(sessionLabel({ title: "Setting up TTS", preview: "hey can you" }, "20260906_214751_iv1620"))
      .toBe("Setting up TTS");
    expect(sessionLabel({ title: null, preview: "hey can you" }, "20260906_214751_iv1620"))
      .toBe("hey can you");
    expect(sessionLabel({}, "20260906_214751_iv1620")).toBe("20260906_214751_iv1620");
  });

  it("treats a whitespace title as no title", () => {
    expect(sessionLabel({ title: "   ", preview: " opening words " }, "id")).toBe("opening words");
    expect(hasSessionTitle({ title: "   " })).toBe(false);
    expect(hasSessionTitle({ title: "Named" })).toBe(true);
  });

  it("never returns an empty label", () => {
    expect(sessionLabel({}, null)).toBe("Untitled session");
    expect(sessionLabel({ title: "", preview: "" }, "  ")).toBe("Untitled session");
  });
});

// #4688: the row's page label is a second label, not the session's name, and
// it is the only thing that says which tab a side-panel session started from.
// The fixture numbers are the one live write on disk when the item was
// triaged (`20261128_091117_ivc296`, platform `browser`).
describe("browserPageLabel", () => {
  it("names the page by its document title, which is what a person recognises", () => {
    expect(browserPageLabel({
      browser_metadata: {
        url: "https://www.youtube.com/watch?v=DhUtuBb41Ug",
        title: "(218) Startups Are Side Projects Now",
      },
    })).toBe("(218) Startups Are Side Projects Now");
  });

  it("falls back to the url while the panel is still waiting for a title", () => {
    // onUpdated re-patches the title as the page loads, so a row with a url
    // and no title is mid-navigation — the url is the honest label, and it
    // arrives trimmed because the extension copies it out of a tab.
    expect(browserPageLabel({
      browser_metadata: { url: "  https://example.com/a  ", title: null },
    })).toBe("https://example.com/a");
    expect(browserPageLabel({ browser_metadata: { url: "https://example.com/a" } }))
      .toBe("https://example.com/a");
  });

  it("says there is no page for a session that never came from the panel", () => {
    // Empty, not "Untitled": a mission-control row has no page, and the row
    // renders nothing rather than a blank line that reads as a truncation.
    expect(browserPageLabel({})).toBe("");
    expect(browserPageLabel({ browser_metadata: null })).toBe("");
    expect(browserPageLabel({ browser_metadata: undefined })).toBe("");
    expect(browserPageLabel({ browser_metadata: {} })).toBe("");
    expect(browserPageLabel({ browser_metadata: { title: "   ", url: "" } })).toBe("");
    expect(browserPageLabel({ browser_metadata: { title: null, url: null } })).toBe("");
  });
});

describe("activityLabel", () => {
  it("is empty with no activity, so an idle row renders nothing", () => {
    expect(activityLabel(null)).toBe("");
    expect(activityLabel(undefined)).toBe("");
  });

  it("joins the detail, which is what tells a quick read from a long build", () => {
    expect(activityLabel({ kind: "tool", label: "Bash", detail: "supervisorctl restart", at: 0 } as never))
      .toBe("Bash · supervisorctl restart");
  });

  it("falls back to the kind's own wording when the runner sent no label", () => {
    expect(activityLabel({ kind: "prefill", label: "", detail: "", at: 0 } as never)).toBe("reading context");
  });
});
