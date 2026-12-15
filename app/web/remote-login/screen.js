const screen = document.querySelector("#screen");
const viewport = document.querySelector("#viewport");
const frame = document.querySelector("#frame");
const keyboard = document.querySelector("#keyboard");
const status = document.querySelector("#status");
const instructions = document.querySelector("#instructions");
const reconnect = document.querySelector("#reconnect");
const storageKey = "creatorhub.remote-login";
let token = location.hash.slice(1) || sessionStorage.getItem(storageKey);
if (location.hash) sessionStorage.removeItem(storageKey);
history.replaceState(null, "", location.pathname);

let socket;
let metadata;
let displayed;
let frameUrl;
let pendingUrl;
let finished = false;
let composing = false;
let lastMove = 0;
let resizeTimer;
const messages = {
  queued: "扫码任务排队中，请保持此页打开",
  waiting: "正在等待平台登录页…",
  persisted: "平台已确认，正在保存并校验账号…",
  confirmed: "登录成功。如果页面没有自动关闭，请手动关闭此标签页。",
  expired: "登录已结束，请让发起人重新生成链接",
  error: "登录失败，请让发起人在工作台查看详情",
};
const keys = new Set([
  "Backspace", "Tab", "Enter", "Escape", "Delete", "Home", "End",
  "PageUp", "PageDown", "ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown",
]);

function send(action, payload = {}) {
  if (displayed && socket?.readyState === WebSocket.OPEN) {
    socket.send(JSON.stringify({ action, generation: displayed.generation, ...payload }));
  }
}

function sendViewport() {
  if (socket?.readyState !== WebSocket.OPEN || finished) return;
  socket.send(JSON.stringify({
    action: "resize",
    width: Math.max(320, Math.min(1920, viewport.clientWidth)),
    height: Math.max(360, Math.min(1200, viewport.clientHeight)),
  }));
}

new ResizeObserver(() => {
  clearTimeout(resizeTimer);
  resizeTimer = setTimeout(sendViewport, 150);
}).observe(viewport);

function connect() {
  if (!token) {
    status.textContent = "链接缺少授权，请重新打开完整的邀请链接";
    return;
  }
  reconnect.hidden = true;
  instructions.hidden = false;
  instructions.textContent = "登录页打开后，请按平台提示扫码，并在需要时完成验证。";
  status.textContent = "正在连接登录窗口…";
  const address = new URL("socket", location.href);
  address.protocol = location.protocol === "https:" ? "wss:" : "ws:";
  socket = new WebSocket(address);
  socket.onopen = () => {
    socket.send(token);
    sendViewport();
  };
  socket.onmessage = ({ data }) => {
    if (typeof data === "string") {
      const update = JSON.parse(data);
      if (update.resume) {
        token = update.resume;
        sessionStorage.setItem(storageKey, token);
      } else if (update.status) {
        if (pendingUrl) URL.revokeObjectURL(pendingUrl);
        pendingUrl = null;
        status.textContent = update.status === "queued" && update.queue_position
          ? messages.queued + " · 当前第 " + update.queue_position + " 位" : messages[update.status];
        screen.hidden = true;
        displayed = null;
        finished = ["confirmed", "expired", "error"].includes(update.status);
        instructions.hidden = true;
        if (finished) {
          sessionStorage.removeItem(storageKey);
          if (frameUrl) URL.revokeObjectURL(frameUrl);
          frameUrl = null;
          frame.removeAttribute("src");
          if (update.status === "confirmed") window.close();
        }
      } else {
        metadata = update;
      }
      return;
    }
    if (!metadata) return;
    const info = metadata;
    metadata = null;
    if (pendingUrl) URL.revokeObjectURL(pendingUrl);
    const url = URL.createObjectURL(data);
    pendingUrl = url;
    const image = new Image();
    image.onload = () => {
      if (pendingUrl !== url || finished) return;
      if (frameUrl) URL.revokeObjectURL(frameUrl);
      frameUrl = url;
      pendingUrl = null;
      displayed = info;
      frame.src = url;
      screen.hidden = false;
      instructions.hidden = true;
      const nextStatus = "请在下方页面完成平台登录与验证";
      if (status.textContent !== nextStatus) status.textContent = nextStatus;
    };
    image.src = url;
  };
  socket.onclose = ({ code }) => {
    if (pendingUrl) URL.revokeObjectURL(pendingUrl);
    pendingUrl = null;
    displayed = null;
    screen.hidden = true;
    if (finished) return;
    status.textContent = code === 1008 ? "链接已失效，或正在另一个窗口使用" : "连接已断开";
    reconnect.hidden = false;
  };
}

function point(event) {
  const rect = frame.getBoundingClientRect();
  const bound = (value, limit) => Math.max(0, Math.min(limit - 1, value));
  return {
    x: bound((event.clientX - rect.left) * displayed.width / rect.width, displayed.width),
    y: bound((event.clientY - rect.top) * displayed.height / rect.height, displayed.height),
  };
}

frame.addEventListener("pointerdown", (event) => {
  if (!displayed || event.button !== 0) return;
  event.preventDefault();
  keyboard.focus({ preventScroll: true });
  frame.setPointerCapture(event.pointerId);
  send("down", point(event));
});
frame.addEventListener("pointermove", (event) => {
  const now = performance.now();
  if (!displayed || now - lastMove < 25) return;
  lastMove = now;
  send("move", point(event));
});
for (const name of ["pointerup", "pointercancel"]) {
  frame.addEventListener(name, (event) => {
    if (displayed) send("up", point(event));
  });
}
frame.addEventListener("wheel", (event) => {
  if (!displayed) return;
  event.preventDefault();
  const amount = event.deltaMode === 1 ? 16 : event.deltaMode === 2 ? displayed.height : 1;
  const clamp = (delta) => Math.max(-2000, Math.min(2000, delta * amount));
  send("scroll", { ...point(event), dx: clamp(event.deltaX), dy: clamp(event.deltaY) });
}, { passive: false });
keyboard.addEventListener("keydown", (event) => {
  if (event.isComposing || composing) return;
  let key = event.key;
  if ((event.ctrlKey || event.metaKey) && ["a", "z"].includes(key.toLowerCase())) {
    key = "ControlOrMeta+" + (event.shiftKey && key.toLowerCase() === "z" ? "Shift+" : "") + key.toLowerCase();
  } else {
    if (!keys.has(key) || event.ctrlKey || event.metaKey || event.altKey) return;
    if (key === "Tab" && event.shiftKey) key = "Shift+Tab";
  }
  event.preventDefault();
  send("key", { key });
});
keyboard.addEventListener("compositionstart", () => { composing = true; });
keyboard.addEventListener("compositionend", () => {
  composing = false;
  if (keyboard.value) send("text", { text: keyboard.value });
  keyboard.value = "";
});
keyboard.addEventListener("input", (event) => {
  if (composing || event.isComposing) return;
  if (keyboard.value) send("text", { text: keyboard.value });
  keyboard.value = "";
});
reconnect.addEventListener("click", connect);
connect();
