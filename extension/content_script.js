(() => {
  if (globalThis.geminiFixtureListener) return;
  globalThis.geminiFixtureListener = true;
  let refs = new Map();
  const fixture = location.protocol === "http:" && location.hostname === "127.0.0.1";
  const valid = element => element instanceof HTMLButtonElement &&
    element.type === "button" && !element.form && !element.disabled &&
    element.isConnected && (fixture ? element.hasAttribute("data-gemini-fixture-action")
      : !element.closest("[contenteditable], [role=dialog], [aria-modal=true]") &&
        !/delete|remove|erase|reset|confirm|pay|buy|submit|upload|send|sign.?in|log.?in|删除|移除|清空|确认|支付|发送|提交|登录/i
          .test(element.textContent + " " + (element.getAttribute("aria-label") || "")));
  const title = () => (fixture && !/^Gemini Tab Fixture [a-f0-9]{24}$/.test(document.title))
    ? "" : document.title.slice(0, 200);

  chrome.runtime.onMessage.addListener((message, sender, respond) => {
    if (sender.id !== chrome.runtime.id || self !== top) return;
    if (message.op === "clear") {
      refs.clear();
      respond({});
    } else if (message.op === "identify") {
      respond({origin: location.origin});
    } else if (message.op === "snapshot") {
      refs = new Map();
      const elements = [];
      if (title()) {
        for (const element of document.querySelectorAll(fixture ? "button[data-gemini-fixture-action]" : "button")) {
          if (!valid(element)) continue;
          if (!element.getClientRects().length || getComputedStyle(element).visibility !== "visible") continue;
          const element_ref = "e" + (elements.length + 1);
          refs.set(element_ref, element);
          // Only public fixture labels leave the page.
          const label = fixture ? "Fixture button " + (elements.length + 1)
            : (element.getAttribute("aria-label") || element.textContent || "").trim().slice(0, 120)
              .replace(/https?:\S+|[\w.+-]+@[\w.-]+|\b[A-Za-z0-9_-]{18,}\b|\d{6,}/g, "[redacted]");
          elements.push({element_ref, role: "button", name: label || "Button " + (elements.length + 1)});
          if (elements.length === 64) break;
        }
      }
      respond({title: title(), elements});
    } else if (message.op === "target") {
      const element = refs.get(message.ref);
      const viewport = visualViewport;
      if (!title() || !valid(element) || !viewport || document.visibilityState !== "visible") {
        respond({title: title()});
        return;
      }
      const rect = element.getBoundingClientRect();
      const x = rect.left + rect.width / 2;
      const y = rect.top + rect.height / 2;
      if (rect.width > 0 && rect.height > 0 && element.contains(document.elementFromPoint(x, y))) {
        respond({title: title(), point: [x, y],
          viewport: [innerWidth, innerHeight, devicePixelRatio, viewport.scale, viewport.offsetLeft, viewport.offsetTop]});
      } else {
        respond({title: title()});
      }
    }
  });
})();
