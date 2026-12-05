const sdk = "https://esm.sh/@elevenlabs/client@1.39.1?bundle&target=es2022";
const element = (id) => document.getElementById(id);
const transcript = element("transcript");
const status = element("status");
const taskForm = element("task-form");
const description = element("description");
const messageForm = element("message-form");
const message = element("message");
const voiceHelp = element("voice-help");
const canSpeak = window.isSecureContext && Boolean(navigator.mediaDevices?.getUserMedia);

let configured = false;
let voiceState = "Verbindung wird geprüft";
let conversation;
let busy = false;
let mode;
let proposal;

async function api(path, body) {
  const request = body === undefined ? {} : {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  };
  const response = await fetch(`/studio/api/${path}`, request);
  if (response.status === 401) throw new Error("Bitte melde dich erneut am Gateway an.");
  const data = await response.json();
  if (!response.ok) throw new Error(data.error);
  return data;
}

function report(id, text = "") {
  const output = element(id);
  output.textContent = text;
  output.hidden = !text;
}

function updateControls() {
  element("start-voice").disabled = !configured || !canSpeak || busy || Boolean(conversation);
  element("start-text").disabled = !configured || busy || Boolean(conversation);
  element("end").hidden = !conversation;
  element("end").disabled = busy;
  messageForm.hidden = !conversation;
  status.textContent = voiceState;
  status.dataset.active = Boolean(conversation);
}

function appendMessage(role, text) {
  if (!text) return;
  element("welcome").hidden = true;
  const entry = document.createElement("article");
  entry.className = "line";
  const author = document.createElement("small");
  author.textContent = role === "user" ? "Du" : "Assistent";
  const content = document.createElement("p");
  content.textContent = text;
  entry.append(author, content);
  transcript.append(entry);
  transcript.scrollTop = transcript.scrollHeight;
}

function proposeTask(parameters) {
  const value = typeof parameters?.description === "string" ? parameters.description.trim() : "";
  if (!value || value.length > 500) return "Der Vorschlag braucht eine Beschreibung mit maximal 500 Zeichen.";
  if (description.value.trim()) return "Das Aufgabenfeld ist belegt. Bitte zuerst die vorhandene Aufgabe prüfen.";
  description.value = value;
  proposal = value;
  element("task-label").textContent = "Aufgabenvorschlag";
  element("task-status").textContent = "Prüfe den Vorschlag und speichere ihn, wenn er passt.";
  return "Der Vorschlag steht zur Bestätigung im Aufgabenfeld. Er wurde noch nicht gespeichert oder ausgeführt.";
}

async function start(textOnly) {
  if (busy || conversation) return;
  busy = true;
  voiceState = textOnly ? "Textchat wird verbunden" : "Mikrofon wird verbunden";
  updateControls();
  report("conversation-error");
  let disconnected = false;
  mode = undefined;
  try {
    const { Conversation } = await import(sdk);
    const { signed_url: signedUrl, agent_id: agentId } = await api("session", {});
    const next = await Conversation.startSession({
      ...(signedUrl ? { signedUrl } : { agentId }),
      connectionType: "websocket",
      textOnly,
      clientTools: { propose_task: proposeTask },
      onMessage: ({ role, source, message: text }) => appendMessage(role || source, text),
      onModeChange: (event) => {
        mode = event.mode;
        if (conversation && !textOnly) {
          voiceState = mode === "speaking" ? "Assistent spricht" : "Mikrofon aktiv";
          updateControls();
        }
      },
      onDisconnect: (details) => {
        disconnected = true;
        conversation = undefined;
        voiceState = "Gespräch beendet";
        if (details.reason === "error") report("conversation-error", "Die Gesprächsverbindung wurde unterbrochen.");
        updateControls();
      },
      onError: () => report("conversation-error", "Im Gespräch ist ein Fehler aufgetreten."),
    });
    if (!disconnected) {
      conversation = next;
      voiceState = textOnly ? "Textchat verbunden" : mode === "speaking" ? "Assistent spricht" : "Mikrofon aktiv";
    }
  } catch (error) {
    voiceState = "Gespräch nicht verbunden";
    const text = error.name === "NotAllowedError" ? "Erlaube den Mikrofonzugriff im Browser." : error.message;
    report("conversation-error", text || "Gespräch konnte nicht gestartet werden.");
  } finally {
    busy = false;
    updateControls();
    if (textOnly && conversation) message.focus();
  }
}

async function end() {
  if (!conversation || busy) return;
  busy = true;
  updateControls();
  try {
    await conversation.endSession();
    conversation = undefined;
    voiceState = "Gespräch beendet";
  } catch {
    report("conversation-error", "Gespräch konnte nicht beendet werden. Lade die Seite neu.");
  } finally {
    busy = false;
    updateControls();
  }
}

function showTask(task, prepend = false) {
  const entry = document.createElement("li");
  const content = document.createElement("p");
  content.textContent = task.description;
  const meta = document.createElement("small");
  meta.textContent = new Date(task.recorded_at * 1000).toLocaleString("de-DE", {
    dateStyle: "short", timeStyle: "short",
  }) + (task.source === "voice" ? " · Assistent" : "");
  entry.append(content, meta);
  const list = element("task-list");
  if (prepend) list.prepend(entry);
  else list.append(entry);
  element("tasks-empty").hidden = true;
}

element("start-voice").addEventListener("click", () => start(false));
element("start-text").addEventListener("click", () => start(true));
element("end").addEventListener("click", end);

messageForm.addEventListener("submit", (event) => {
  event.preventDefault();
  const text = message.value.trim();
  if (!text || !conversation) return;
  try {
    conversation.sendUserMessage(text);
    appendMessage("user", text);
    messageForm.reset();
  } catch {
    report("conversation-error", "Nachricht konnte nicht gesendet werden.");
  }
});

taskForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  const value = description.value.trim();
  if (!value) return;
  const button = taskForm.querySelector("button");
  if (button.disabled) return;
  button.disabled = true;
  description.readOnly = true;
  report("task-error");
  try {
    const { task } = await api("tasks", { description: value, source: proposal ? "voice" : "manual" });
    showTask(task, true);
    taskForm.reset();
    proposal = undefined;
    element("task-label").textContent = "Neue Aufgabe";
    element("task-status").textContent = "Aufgabe gespeichert.";
  } catch (error) {
    report("task-error", error.message);
  } finally {
    button.disabled = false;
    description.readOnly = false;
  }
});

api("status").then((data) => {
  configured = data.voice_configured;
  voiceState = configured ? "Bereit" : "ElevenLabs fehlt";
  report("voice-help", !configured ? "Auf dem Server ist noch kein ElevenLabs-Agent eingerichtet."
    : !canSpeak ? "Öffne das Studio über HTTPS, um das Mikrofon zu verwenden. Textchat ist verfügbar." : "");
}).catch((error) => {
  voiceState = "Status nicht verfügbar";
  report("conversation-error", error.message);
}).finally(updateControls);

description.readOnly = true;
taskForm.querySelector("button").disabled = true;
api("tasks").then(({ tasks }) => {
  element("tasks-empty").textContent = "Noch keine Aufgaben gespeichert.";
  tasks.forEach((task) => showTask(task));
}).catch((error) => {
  element("tasks-empty").hidden = true;
  report("task-error", error.message);
}).finally(() => {
  description.readOnly = false;
  taskForm.querySelector("button").disabled = false;
});

window.addEventListener("pagehide", () => { void conversation?.endSession(); });
