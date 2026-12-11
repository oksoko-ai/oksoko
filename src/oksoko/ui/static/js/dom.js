import {t} from "./i18n.js";

export function h(tag, props, ...children) {
  const element = document.createElement(tag);
  for (const [key, value] of Object.entries(props ?? {})) {
    if (key.startsWith("on") && typeof value === "function") {
      element.addEventListener(key.slice(2).toLowerCase(), value);
    } else if (key === "value") {
      element.value = value;
    } else if (value !== false && value != null) {
      element.setAttribute(key, value === true ? "" : String(value));
    }
  }
  const append = child => {
    if (Array.isArray(child)) child.forEach(append);
    else if (child instanceof Node) element.append(child);
    else if (child != null && child !== false) {
      const text = document.createTextNode("");
      text.textContent = String(child);
      element.append(text);
    }
  };
  children.forEach(append);
  if (tag === "select" && props?.value != null) element.value = props.value;
  return element;
}

export function button(label, action, options = {}) {
  return h("button", {type: "button", class: "button", onclick: action, ...options}, label);
}

export function primary(label, action, options = {}) {
  return button(label, action, {class: "button primary", ...options});
}

export function copper(label, action, options = {}) {
  return button(label, action, {class: "button copper", ...options});
}

export function field(label, input) {
  return h("label", {class: "field"}, h("span", null, label), input);
}

export function empty(message) {
  return h("div", {class: "card empty muted"}, message);
}

export function pill(label, tone = "neutral") {
  return h("span", {class: "pill " + tone}, h("span", {class: "dot", "aria-hidden": "true"}), label);
}

export function errorBox() {
  return h("p", {role: "alert", class: "error", hidden: true});
}

export function showError(target, error) {
  target.textContent = error?.message || "";
  target.hidden = !error;
}

export function showDialog(title, content) {
  const heading = h("h2", {id: "dialog-" + ++dialogSequence}, title);
  const dialog = h("dialog", {"aria-labelledby": heading.id},
    h("div", {class: "row between"}, heading, button(t("close"), () => dialog.close(), {class: "button ghost compact"})),
    content);
  dialog.addEventListener("close", () => dialog.remove(), {once: true});
  document.getElementById("dialogs").append(dialog);
  dialog.showModal();
  return dialog;
}

let dialogSequence = 0;

export function run(button, error, action) {
  if (button.disabled) return;
  button.disabled = true;
  showError(error, null);
  return Promise.resolve().then(action).catch(problem => {
    if (problem.name !== "AbortError") showError(error, problem);
  }).finally(() => { button.disabled = false; });
}


export function connectionBanner(refresh) {
  const message = h("p", {class: "error wrap", role: "status"});
  const retry = button(t("retry"), () => void refresh(), {class: "button compact"});
  let previous;
  let timer;
  const element = h("div", {class: "row connection-banner", hidden: true}, message, retry);
  return {
    element,
    update(problem) {
      if (previous === problem) return;
      previous = problem;
      element.hidden = !problem;
      message.textContent = problem?.message ?? "";
      message.hidden = !problem;
      clearTimeout(timer);
      const delay = (problem?.retryAt || 0) - Date.now();
      retry.disabled = delay > 0;
      if (delay > 0) timer = setTimeout(() => { retry.disabled = false; }, delay);
    },
  };
}


export function promptCounter(input, id, max, maxBytes) {
  const counter = h("p", {class: "muted", id});
  input.setAttribute("aria-describedby", id);
  function update() {
    const text = input.value.trim();
    const used = [...text].length;
    const tooLarge = maxBytes && new TextEncoder().encode(text).length > maxBytes;
    const limit = used > max ? t("charLimit") : tooLarge ? t("charSizeLimit") : "";
    counter.textContent = t("charCount", {used, max}) + (limit ? " · " + limit : "");
    counter.classList.toggle("error", Boolean(limit));
    input.setCustomValidity(limit);
  }
  input.addEventListener("input", update);
  update();
  return {counter, update};
}
