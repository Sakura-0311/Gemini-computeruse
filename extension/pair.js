const output = document.querySelector("output");
const status = document.querySelector("#status");

async function refresh() {
  try {
    const state = await chrome.runtime.sendMessage({type: "status"});
    const lines = [state.connected ? "Bridge connected" : "Bridge disconnected"];
    if (state.epoch) lines.push("epoch " + state.epoch);
    lines.push(state.lease ? "Tab paired: " + state.lease.origin : "No paired tab");
    status.textContent = lines.join(" · ");
  } catch {
    status.textContent = "Bridge unavailable";
  }
}

document.querySelector("#disconnect").addEventListener("click", async () => {
  await chrome.runtime.sendMessage({type: "disconnect"});
  await refresh();
});

document.querySelector("#reconnect").addEventListener("click", async () => {
  await chrome.runtime.sendMessage({type: "reconnect"});
  setTimeout(refresh, 300);
});

document.querySelector("form").addEventListener("submit", async event => {
  event.preventDefault();
  try {
    const [tab] = await chrome.tabs.query({active: true, currentWindow: true});
    const pairing = document.querySelector("input").value.trim();
    document.querySelector("input").value = "";
    const result = await chrome.runtime.sendMessage({type: "pair", tab: tab.id, pairing});
    output.textContent = result.ok ? "Tab paired" : result.code;
    await refresh();
  } catch {
    output.textContent = "Pairing unavailable";
  }
});

void refresh();