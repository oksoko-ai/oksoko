import {get, post} from "../api.js";
import {button, copper, empty, errorBox, field, h, pill, primary, run, showDialog, showError} from "../dom.js";
import {t} from "../i18n.js";
import {svgIcon} from "../icons.js";
import {isActive, requestId, store} from "../store.js";
import {attribution, chooseFolder} from "./projects.js";

const chatPath = id => "/api/chats/" + encodeURIComponent(id);
const pendingMessages = new Map();

function workCard(job) {
  const content = h("div", {class: "stack tight"});
  const details = h("details", {ontoggle: () => {
    if (!details.open || content.childNodes.length) return;
    content.textContent = t("loading");
    void get("/api/work/" + encodeURIComponent(job.id) + "?include=who_did_the_work")
      .then(data => content.replaceChildren(attribution(data.who_did_the_work)))
      .catch(problem => { content.textContent = problem.message; });
  }}, h("summary", null, t("attribution")), content);
  return h("article", {class: "card"}, h("div", {class: "row between"}, h("h3", null, job.title),
    pill(t(job.status), isActive(job) ? "info" : job.status === "succeeded" ? "ok" : "warn")),
  job.steps?.length > 0 && h("ul", null, job.steps.map(step => h("li", null, step.label))),
  job.result && h("p", {class: "wrap"}, job.result), job.error && h("p", {class: "error"}, job.error), details);
}

export function mountChat(ctx) {
  let chats = [];
  let jobs = [];
  let chat = null;
  let busy = false;
  let composerMode = "chat";
  let selection = 0;
  let threadSignature;
  const error = errorBox();
  const thread = h("div", {class: "stack chat-thread"});
  const editor = h("textarea", {
    maxlength: "8000",
    rows: "2",
    placeholder: t("chatPlaceholder"),
    "aria-label": t("message"),
    oninput: () => {
      store.drafts.set(store.chatId, editor.value);
      updateComposer();
    },
    onkeydown: event => {
      if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
        event.preventDefault();
        submitComposer();
      }
    },
  });
  const send = copper(svgIcon("send", 18), null, {
    type: "submit",
    class: "button copper send-circle",
    "aria-label": t("send"),
    title: t("send"),
  });
  const modeChatBtn = h("button", {
    type: "button",
    "aria-pressed": "true",
    onclick: () => setMode("chat"),
  }, t("chat"));
  const modeWorkBtn = h("button", {
    type: "button",
    "aria-pressed": "false",
    onclick: () => setMode("work"),
  }, t("assignShort"));
  const modeSwitch = h("div", {class: "segmented", role: "group", "aria-label": t("chooseAction")},
    modeChatBtn, modeWorkBtn);
  const folder = button("", () => selectFolder(), {class: "button compact"});
  const noFolder = button(t("noFolder"), () => { store.folder = ""; updateComposer(); }, {class: "button ghost compact"});
  const form = h("form", {class: "card composer", onsubmit: event => {
    event.preventDefault();
    submitComposer();
  }},
  editor,
  error,
  h("div", {class: "composer-bar"},
    h("div", {class: "row"}, folder, noFolder),
    h("div", {class: "row"}, modeSwitch, send)));

  const mainCol = h("div", {class: "chat-main"}, thread, form);
  const mobileHistory = button(t("recentChats"), () => {
    let menu;
    menu = showDialog(t("recentChats"), historyList(() => menu.close()));
  }, {class: "button compact"});
  ctx.stage.append(h("section", {class: "view"},
    h("div", {class: "chat-mobile-bar"},
      mobileHistory,
      button([svgIcon("plus", 15), t("newChat")], () => changeChat(null), {class: "button compact"})),
    mainCol));

  function setMode(next) {
    composerMode = next;
    modeChatBtn.setAttribute("aria-pressed", String(next === "chat"));
    modeWorkBtn.setAttribute("aria-pressed", String(next === "work"));
    updateComposer();
  }

  function submitComposer() {
    if (composerMode === "work") {
      assign();
      return;
    }
    void sendChat();
  }

  function selectFolder(onChoose = updateComposer) {
    chooseFolder(value => {
      store.folder = value;
      updateComposer();
      onChoose();
    }, store.folder);
  }

  function updateComposer() {
    send.disabled = busy || (composerMode === "chat" && !editor.value.trim());
    send.setAttribute("aria-label", t(busy ? "sending" : composerMode === "work" ? "assign" : "send"));
    const folderLabel = store.folder ? store.folder.split("/").filter(Boolean).pop() || store.folder : t("addFolder");
    folder.replaceChildren(svgIcon(store.folder ? "folder" : "plus", 14), h("span", null, folderLabel));
    folder.title = store.folder || t("context");
    noFolder.hidden = !store.folder;
  }

  function historyList(afterSelect = () => {}) {
    const open = id => {
      afterSelect();
      changeChat(id);
    };
    return h("div", {class: "stack tight"},
      button([svgIcon("plus", 15), t("newChat")], () => open(null)),
      chats.length ? chats.map(item => button(item.title, () => open(item.id),
        {"aria-pressed": String(item.id === store.chatId)})) : h("p", {class: "muted"}, t("noChats")));
  }

  function render() {
    ctx.syncChats?.(chats);
    const inlineJobs = jobs.filter(job => job.chat_id === store.chatId);
    const next = JSON.stringify([store.chatId, chat?.messages, inlineJobs]);
    if (threadSignature === next) return;
    threadSignature = next;
    const messages = chat?.messages ?? [];
    const hasContent = messages.length > 0 || inlineJobs.length > 0;
    const isLoading = Boolean(store.chatId && !chat);
    mainCol.classList.toggle("is-empty", !hasContent && !isLoading);
    if (hasContent) {
      thread.replaceChildren(
        ...messages.map(message => h("article", {class: "message " + (message.role === "user" ? "user" : "assistant")},
          h("strong", null, message.role === "user" ? t("you") : "Oksoko"), h("p", {class: "wrap"}, message.text))),
        ...inlineJobs.map(workCard));
    } else if (isLoading) {
      thread.replaceChildren(empty(t("loading")));
    } else {
      thread.replaceChildren(h("div", {class: "chat-hero"},
        h("div", {class: "chat-hero-mark", "aria-hidden": "true"}, svgIcon("logo", 26)),
        h("h2", null, t("chatGreeting")),
        h("p", null, t("newChatHint"))));
    }
  }

  function changeChat(id) {
    selection++;
    store.chatId = id;
    chat = null;
    editor.value = store.drafts.get(id) || "";
    showError(error, null);
    updateComposer();
    render();
    void ctx.refresh();
  }

  function update(state) {
    if (Array.isArray(state.chats)) {
      chats = state.chats;
      ctx.syncChats?.(chats);
    }
    if (Array.isArray(state.jobs)) {
      jobs = state.jobs;
      render();
    }
  }

  async function refresh(state) {
    if (state.jobs) jobs = state.jobs;
    if (Array.isArray(state.chats)) chats = state.chats;
    const id = store.chatId;
    const owner = selection;
    const results = await Promise.allSettled([get("/api/chats"), id ? get(chatPath(id)) : Promise.resolve({chat: null})]);
    if (ctx.signal.aborted || owner !== selection) return;
    const [historyResult, chatResult] = results;
    if (historyResult.status === "fulfilled") chats = historyResult.value.chats;
    else if (historyResult.reason.name !== "AbortError") showError(error, historyResult.reason);
    if (!busy) {
      if (chatResult.status === "fulfilled") chat = chatResult.value.chat;
      else if (chatResult.reason.name !== "AbortError") showError(error, chatResult.reason);
    }
    render();
  }

  async function sendChat() {
    const text = editor.value.trim();
    if (!text || busy) return;
    busy = true;
    updateComposer();
    showError(error, null);
    const owner = selection;
    let id = store.chatId;
    try {
      if (!id) {
        const created = (await post("/api/chats")).chat;
        id = created.id;
        if (ctx.sessionSignal.aborted) return;
        store.drafts.set(id, store.drafts.get(null) ?? text);
        if (!ctx.signal.aborted && owner === selection) {
          store.drafts.delete(null);
          store.chatId = id;
          chat = created;
          render();
        }
      }
      const saved = pendingMessages.get(id);
      const request = saved?.text === text ? saved : {text, request_id: requestId()};
      pendingMessages.set(id, request);
      const response = await post(chatPath(id) + "/messages", request);
      pendingMessages.delete(id);
      if (store.drafts.get(id)?.trim() === text) store.drafts.delete(id);
      if (!ctx.signal.aborted && owner === selection) {
        chat = response.chat;
        editor.value = store.drafts.get(id) || "";
        render();
      }
    } catch (problem) {
      if (problem.retryable) pendingMessages.delete(id);
      if (problem.name !== "AbortError" && !ctx.signal.aborted && owner === selection) showError(error, problem);
    } finally {
      busy = false;
      updateComposer();
      if (!ctx.signal.aborted) void ctx.refresh();
    }
  }

  function assign() {
    const sourceChat = store.chatId;
    const sourceDraft = editor.value;
    const draft = h("textarea", {value: sourceDraft, required: true, maxlength: "8000"});
    const context = button(store.folder || t("context"), () => selectFolder(() => {
      context.textContent = store.folder;
    }));
    const note = errorBox();
    let signature = "";
    let id;
    const submit = copper(t("assign"), null, {type: "submit"});
    const dialog = showDialog(t("assign"), h("form", {class: "stack", onsubmit: event => {
      event.preventDefault();
      void run(submit, note, async () => {
        const text = draft.value.trim();
        if (!text) return;
        const body = {text, mode: "council", ...(store.folder ? {folder: store.folder} : {})};
        const next = JSON.stringify(body);
        if (next !== signature) {
          signature = next;
          id = requestId();
        }
        const {job} = await post(sourceChat ? chatPath(sourceChat) + "/work" : "/api/work",
          {...body, request_id: id});
        if (store.drafts.get(sourceChat) === sourceDraft) store.drafts.delete(sourceChat);
        dialog.close();
        setMode("chat");
        ctx.toast(t("queued"));
        if (!ctx.signal.aborted) changeChat(job.chat_id);
      });
    }}, field(t("assignment"), draft), h("div", {class: "row"}, context, pill(t("readOnly"))), note, submit));
  }

  editor.value = store.drafts.get(store.chatId) || "";
  updateComposer();
  render();
  return {refresh, update, selectChat: changeChat};
}
