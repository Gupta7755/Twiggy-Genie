// The chat page: streamed replies, tool trace, preview card, cart, live order and voice.
// Everything from the server is added as text, never as HTML.
"use strict";

const $ = (id) => document.getElementById(id);
const messages = $("messages");
const box = $("message");
let busy = false;

function make(tag, className, text) {
  const element = document.createElement(tag);
  if (className) element.className = className;
  if (text !== undefined) element.textContent = text;
  return element;
}

const rupees = (amount) => "₹" + amount.toLocaleString("en-IN");

function add(element) {
  const nearEnd = messages.scrollHeight - messages.scrollTop - messages.clientHeight < 160;
  $("welcome").hidden = true;
  messages.append(element);
  if (nearEnd) messages.scrollTop = messages.scrollHeight;
  return element;
}

const bubble = (who, text = "") => add(make("div", `bubble ${who}`, text));

// Reading a stream of events -------------------------------------------------

async function* readEvents(response) {
  const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
  let waiting = "";
  while (true) {
    const { value, done } = await reader.read();
    if (done) return;
    waiting += value;
    const parts = waiting.split("\n\n");
    waiting = parts.pop();
    for (const part of parts) {
      const event = { name: "message", data: "" };
      for (const line of part.split("\n")) {
        if (line.startsWith("event: ")) event.name = line.slice(7);
        if (line.startsWith("data: ")) event.data += line.slice(6);
      }
      if (event.data) yield { name: event.name, data: JSON.parse(event.data) };
    }
  }
}

// One message ----------------------------------------------------------------

async function send(text, { confirm, pick } = {}) {
  if (busy || (!text && !confirm)) return;
  busy = true;
  const aloud = voice.take();
  let spoken = "";
  $("send").disabled = true;
  retireButtons();
  bubble("me", confirm ? "Confirm order" : text);
  messages.scrollTop = messages.scrollHeight;
  const thinking = add(make("div", "thinking", "Genie is thinking"));

  let reply = null; // the bubble being written
  let trace = null; // the list of tool calls
  let finished = false;
  const show = (element) => {
    add(element);
    if (thinking.isConnected) add(thinking); // keep it last
    return element;
  };

  const handle = {
    text({ text: words }) {
      reply ??= show(make("div", "bubble genie"));
      reply.textContent += words;
      spoken += words;
      messages.scrollTop = messages.scrollHeight;
    },
    text_end() { reply = null; spoken += "\n"; },
    tool_start({ id, tool, input }) {
      reply = null;
      trace ??= show(make("div", "trace"));
      trace.append(toolLine(id, tool, input));
    },
    tool_end({ id, ok, summary, ms, result }) {
      const line = document.getElementById(`tool-${id}`);
      line.classList.replace("running", ok ? "good" : "refused");
      line.querySelector(".what").textContent = summary;
      line.querySelector(".ms").textContent = `${ms} ms`;
      line.querySelector("pre").textContent += `\n\nResult\n${JSON.stringify(result, null, 2)}`;
    },
    cart: loadCart,
    preview(preview) { show(previewCard(preview)); },
    second_yes({ confirm: id }) { show(confirmButtons("Yes, order anyway", id)); },
    dishes({ dishes }) { show(dishButtons(dishes)); },
    question({ choices }) { show(choiceButtons(choices)); },
    order({ order_id }) { follow(order_id); },
    error({ text: words }) { show(make("div", "bubble genie problem", words)); },
    done() { finished = true; },
  };

  try {
    const response = await fetch("/api/chat", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(confirm ? { confirm } : { message: text, pick }),
    });
    if (response.status === 401) location.href = "/login";
    if (!response.ok) {
      const { hint } = await response.json().catch(() => ({}));
      handle.error({ text: hint || "Something went wrong. Please try again." });
      finished = true;
    } else {
      for await (const { name, data } of readEvents(response)) {
        if (name === "done") thinking.remove();
        handle[name]?.(data);
      }
    }
  } catch { /* the connection dropped; handled below */ }

  thinking.remove();
  if (!finished) {
    handle.error({ text: "The connection was lost. Check your cart and orders before trying again." });
    loadCart();
    loadOrders();
  }
  if (aloud) voice.speak(spoken); // the preview card is on screen by now
  busy = false;
  $("send").disabled = false;
  if (matchMedia("(hover: hover)").matches) box.focus();
}

const toolNames = {
  search_restaurants: "Search", get_menu: "Menu", add_to_cart: "Change cart", view_cart: "View cart",
  preview_order: "Preview", place_order: "Place order", track_order: "Track", cancel_order: "Cancel",
};

function toolLine(id, tool, input) {
  const line = make("details", "tool running");
  line.id = `tool-${id}`;
  const summary = make("summary");
  summary.append(
    make("b", "", toolNames[tool] || tool), make("span", "what", "Working"), make("span", "ms"),
  );
  line.append(summary, make("pre", "", `${tool}\n${JSON.stringify(input, null, 2)}`));
  return line;
}

// Cards and buttons ------------------------------------------------------------

// Buttons belong to the newest message only.
function retireButtons() {
  for (const element of messages.querySelectorAll(".actions")) element.remove();
}

function button(label, className, action) {
  const element = make("button", className, label);
  element.type = "button";
  element.addEventListener("click", action);
  return element;
}

function confirmButtons(label, id) {
  const actions = make("div", "actions");
  actions.append(
    button(label, "main", () => send("", { confirm: id })),
    button("Change something", "", () => { box.value = ""; box.focus(); }),
  );
  return actions;
}

function choiceButtons(choices) {
  const actions = make("div", "actions");
  for (const choice of choices) actions.append(button(choice, "tap", () => send(choice)));
  return actions;
}

function dishButtons(dishes) {
  const actions = make("div", "actions");
  for (const dish of dishes) {
    const choice = button(`${dish.name}, ${rupees(dish.price_inr)}`, "tap dish",
      () => send(`${dish.name} from ${dish.restaurant_name}`, { pick: dish.dish_id }));
    choice.append(make("small", "", dish.restaurant_name));
    actions.append(choice);
  }
  return actions;
}

function previewCard(preview) {
  const card = make("div", "actions preview");
  const timer = make("span", "timer");
  const ends = Date.parse(preview.expires_at);
  const confirm = confirmButtons(`Confirm ${rupees(preview.total_inr)}`, preview.confirm);
  confirm.classList.remove("actions");
  confirm.classList.add("row");
  const tick = () => {
    const left = Math.max(0, Math.floor((ends - Date.now()) / 1000));
    timer.textContent = left
      ? `Price held for ${Math.floor(left / 60)}:${String(left % 60).padStart(2, "0")}`
      : "This preview has expired. Ask Genie for a new one.";
    if (!left) confirm.querySelector(".main").disabled = true;
    if (!left || !card.isConnected) clearInterval(clock);
  };
  const clock = setInterval(tick, 1000);
  card.append(confirm, timer);
  queueMicrotask(tick);
  timer.textContent = " ";
  return card;
}

// Cart -------------------------------------------------------------------------

async function loadCart() {
  try {
    showCart(await api("GET", "/api/cart"));
  } catch (error) {
    $("cart").replaceChildren(make("p", "problem", error.message));
  }
}

// On a phone the cart and order are folded into one bar. It names whichever matters now.
const bar = { cart: "", order: "" };
function showBar() {
  $("toggle-name").textContent = !bar.cart && bar.order ? "Your order" : "Cart";
  $("toggle-total").textContent = bar.cart || bar.order || "Empty";
}

function showCart(cart) {
  bar.cart = cart.items.length ? rupees(cart.total_inr) : "";
  showBar();
  if (!cart.items.length) {
    $("cart").replaceChildren(make("p", "soft", "Nothing here yet. Ask Genie for something to eat."));
    return;
  }
  const list = make("ul", "items");
  for (const item of cart.items) {
    const line = make("li");
    const count = make("div", "count");
    const less = button("−", "", () => setQuantity(item, item.quantity - 1, line));
    const more = button("+", "", () => setQuantity(item, item.quantity + 1, line));
    less.setAttribute("aria-label", `One less ${item.name}`);
    more.setAttribute("aria-label", `One more ${item.name}`);
    more.disabled = item.quantity >= 20;
    count.append(less, make("span", "", item.quantity), more);
    line.append(make("span", "name", item.name), make("span", "price", rupees(item.line_total_inr)), count);
    for (const warning of cart.warnings.filter((w) => w.dish_id === item.dish_id)) {
      line.append(make("p", "problem", warning.message));
    }
    list.append(line);
  }
  const total = make("p", "total");
  total.append(make("span", "", "Total"), make("b", "", rupees(cart.total_inr)));
  const parts = [make("p", "from", `From ${cart.restaurant_name}`), list];
  for (const warning of cart.warnings.filter((w) => !w.dish_id)) parts.push(make("p", "problem", warning.message));
  $("cart").replaceChildren(...parts, total);
}

async function setQuantity(item, quantity, line) {
  line.querySelector(".count span").textContent = quantity; // show it at once; the server has the last word
  for (const element of $("cart").querySelectorAll("button")) element.disabled = true;
  try {
    showCart(await api("PUT", `/api/cart/items/${encodeURIComponent(item.dish_id)}`, { quantity }));
  } catch (error) {
    await loadCart();
    $("cart").append(make("p", "problem", error.message));
  }
}

// Live order ---------------------------------------------------------------------

const steps = [
  ["PLACED", "Placed"], ["ACCEPTED", "Accepted"], ["PREPARING", "Being prepared"],
  ["OUT_FOR_DELIVERY", "On the way"], ["DELIVERED", "Delivered"],
];
let live = null;

function follow(orderId) {
  live?.close();
  live = new EventSource(`/api/orders/${encodeURIComponent(orderId)}/events`);
  live.addEventListener("order_status", (event) => {
    const order = JSON.parse(event.data);
    showOrder(order);
    if (["DELIVERED", "CANCELLED"].includes(order.status)) live.close(); // or the browser reconnects
  });
}

function showOrder(order) {
  const tracker = $("tracker");
  const reached = steps.findIndex(([status]) => status === order.status);
  const list = make("ol", "steps");
  steps.forEach(([, label], index) => {
    const step = make("li", index < reached ? "past" : index === reached ? "now" : "", label);
    if (index === reached) step.setAttribute("aria-current", "step");
    list.append(step);
  });
  const parts = [make("h2", "", "Your order"), make("p", "from", `${order.restaurant_name}, ${rupees(order.total_inr)}`)];
  if (order.status === "CANCELLED") parts.push(make("p", "problem", "This order was cancelled."));
  else {
    parts.push(list);
    if (order.minutes_left) parts.push(make("p", "soft", `About ${order.minutes_left} min left`));
  }
  if (["PLACED", "ACCEPTED"].includes(order.status)) {
    parts.push(button("Cancel order", "link", async (event) => {
      event.target.disabled = true;
      try {
        await api("POST", `/api/orders/${encodeURIComponent(order.order_id)}/cancel`);
      } catch (error) {
        event.target.replaceWith(make("p", "problem", error.message));
      }
    }));
  }
  bar.order = order.status === "CANCELLED" ? "Cancelled" : steps[reached][1];
  showBar();
  tracker.replaceChildren(...parts);
  tracker.hidden = false;
}

async function loadOrders() {
  const { orders, usual } = await api("GET", "/api/orders");
  if (usual?.items.length && !$("usual")) {
    const names = usual.items.map((item) => item.name).join(", ");
    const again = button(`My usual: ${names}`, "tap", () => send("My usual, please"));
    again.id = "usual";
    $("ideas").prepend(again);
  }
  const active = orders.find((order) => !["DELIVERED", "CANCELLED"].includes(order.status));
  if (active) follow(active.order_id);
}

// Voice -----------------------------------------------------------------------------
// The browser turns speech into text in the message box. The user still presses Send,
// so a misheard word is never sent. A spoken message gets its reply read aloud.

const Recognition = window.SpeechRecognition || window.webkitSpeechRecognition;
const voice = {
  listening: null,
  dictated: false,
  note(words) { $("voice-note").textContent = words; },
  take() { // called when a message is sent
    const dictated = this.dictated;
    this.dictated = false;
    this.listening?.abort();
    this.note("");
    window.speechSynthesis?.cancel();
    return dictated;
  },
  speak(words) {
    if (!window.speechSynthesis || !words.trim()) return;
    const speech = new SpeechSynthesisUtterance(words.replaceAll("₹", "rupees ").replaceAll("•", "").replaceAll("×", ""));
    speech.lang = "en-IN"; // Indian English voices also read Hinglish
    speechSynthesis.speak(speech);
  },
  start() {
    window.speechSynthesis?.cancel();
    const recognition = new Recognition();
    recognition.lang = "en-IN"; // writes Hinglish in Latin letters
    recognition.interimResults = true;
    recognition.onresult = ({ results }) => {
      box.value = [...results].map((result) => result[0].transcript).join("").slice(0, 1000);
      box.dispatchEvent(new Event("input"));
      this.dictated = true;
    };
    recognition.onerror = ({ error }) => {
      if (error === "aborted") return;
      this.note({
        "not-allowed": "The microphone is blocked. Allow it in the browser's site settings, or type.",
        "no-speech": "I did not hear anything. Tap the microphone and try again.",
      }[error] || "Voice is not working right now. Please type your message.");
    };
    recognition.onend = () => {
      this.listening = null;
      $("mic").setAttribute("aria-pressed", "false");
      if (this.dictated) this.note("Check the text, then press Send.");
      box.focus();
    };
    this.note("Listening. Speak in English or Hinglish.");
    $("mic").setAttribute("aria-pressed", "true");
    this.listening = recognition;
    recognition.start();
  },
};
if (Recognition) {
  $("mic").hidden = false;
  $("mic").addEventListener("click", () => (voice.listening ? voice.listening.stop() : voice.start()));
}
addEventListener("pagehide", () => window.speechSynthesis?.cancel());

// Start ----------------------------------------------------------------------------

$("say").addEventListener("submit", (event) => {
  event.preventDefault();
  const text = box.value.trim();
  if (busy || !text) return;
  box.value = "";
  box.style.height = "";
  send(text);
});
box.addEventListener("keydown", (event) => {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
    event.preventDefault();
    $("say").requestSubmit();
  }
});
box.addEventListener("input", () => {
  box.style.height = "";
  box.style.height = `${box.scrollHeight + 2}px`;
});
for (const element of document.querySelectorAll("[data-say]")) {
  element.addEventListener("click", () => send(element.dataset.say));
}
$("new-chat").addEventListener("click", async () => {
  if (busy) return;
  await api("POST", "/api/chat/new");
  location.reload();
});
$("side-toggle").addEventListener("click", () => {
  const open = $("side").classList.toggle("open");
  $("side-toggle").setAttribute("aria-expanded", open);
});

(async () => {
  loadCart();
  loadOrders().catch(() => {});
  const { messages: old } = await api("GET", "/api/chat");
  if (!old.length) $("welcome").hidden = false;
  for (const { role, text } of old) bubble(role === "user" ? "me" : "genie", text);
  messages.scrollTop = messages.scrollHeight;
})();
