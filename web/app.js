const state = {
  user: null,
  shareBaseUrl: "",
  mode: "login",
  room: null,
  invite: null,
  socket: null,
  roster: [],
  localStream: null,
  connections: new Map(),
  pendingCandidates: new Map(),
  toastTimer: null,
};

const $ = selector => document.querySelector(selector);
const authView = $("#auth-view");
const dashboardView = $("#dashboard-view");
const roomView = $("#room-view");
const toast = $("#toast");

async function api(path, options = {}) {
  const response = await fetch(path, {
    credentials: "same-origin",
    ...options,
    headers: { "Content-Type": "application/json", ...(options.headers || {}) },
  });
  const data = response.status === 204 ? null : await response.json();
  if (!response.ok) {
    throw new Error(data?.detail || "Une erreur est survenue. Réessaie.");
  }
  return data;
}

function notify(message) {
  toast.textContent = message;
  toast.classList.add("show");
  clearTimeout(state.toastTimer);
  state.toastTimer = setTimeout(() => toast.classList.remove("show"), 3000);
}

function showView(view) {
  [authView, dashboardView, roomView].forEach(section => section.classList.add("hidden"));
  view.classList.remove("hidden");
  window.scrollTo({ top: 0, behavior: "smooth" });
}

function selectAuthMode(mode) {
  state.mode = mode;
  const registering = mode === "register";
  $("#name-field").classList.toggle("hidden", !registering);
  $("#name-input").required = registering;
  $("#password-input").autocomplete = registering ? "new-password" : "current-password";
  $("#login-tab").classList.toggle("active", !registering);
  $("#register-tab").classList.toggle("active", registering);
  $("#login-tab").setAttribute("aria-selected", String(!registering));
  $("#register-tab").setAttribute("aria-selected", String(registering));
  $("#auth-submit").innerHTML = registering ? "Créer mon compte <span>→</span>" : "Se connecter <span>→</span>";
  $("#auth-error").textContent = "";
}

function setUser(user) {
  state.user = user;
  $("#user-nav").classList.remove("hidden");
  $("#user-name").textContent = user.name;
  $("#greeting-name").textContent = user.name;
}

function showAuthError(message) {
  $("#auth-error").textContent = message;
}

$("#login-tab").addEventListener("click", () => selectAuthMode("login"));
$("#register-tab").addEventListener("click", () => selectAuthMode("register"));

$("#auth-form").addEventListener("submit", async event => {
  event.preventDefault();
  showAuthError("");
  const payload = {
    email: $("#email-input").value.trim(),
    password: $("#password-input").value,
  };
  if (state.mode === "register") payload.name = $("#name-input").value.trim();
  const submit = $("#auth-submit");
  submit.disabled = true;
  try {
    const result = await api(`/api/auth/${state.mode === "register" ? "register" : "login"}`, {
      method: "POST",
      body: JSON.stringify(payload),
    });
    setUser(result.user);
    $("#password-input").value = "";
    await openDashboard();
  } catch (error) {
    showAuthError(error.message);
  } finally {
    submit.disabled = false;
  }
});

$("#logout-button").addEventListener("click", async () => {
  try {
    await api("/api/auth/logout", { method: "POST", body: "{}" });
    cleanupRoom();
    state.user = null;
    $("#user-nav").classList.add("hidden");
    showView(authView);
  } catch (error) {
    notify(error.message);
  }
});

async function openDashboard() {
  showView(dashboardView);
  await loadRooms();
  const params = new URLSearchParams(location.search);
  const roomId = params.get("room");
  const invite = params.get("invite");
  if (roomId) {
    history.replaceState(null, "", "/");
    await joinRoom(roomId, invite);
  }
}

async function loadRooms() {
  const list = $("#room-list");
  list.replaceChildren();
  try {
    const result = await api("/api/rooms");
    $("#empty-rooms").classList.toggle("hidden", result.rooms.length > 0);
    result.rooms.forEach(room => list.append(createRoomCard(room)));
  } catch (error) {
    notify(error.message);
  }
}

function createRoomCard(room) {
  const card = document.createElement("article");
  card.className = "room-card";
  const top = document.createElement("div");
  top.className = "room-card-top";
  const symbol = document.createElement("span");
  symbol.className = "room-symbol";
  symbol.textContent = "✳";
  const visibility = document.createElement("span");
  visibility.className = "room-visibility";
  visibility.textContent = room.visibility === "private" ? "Privé" : "Public";
  top.append(symbol, visibility);
  const name = document.createElement("h3");
  name.textContent = room.name;
  const info = document.createElement("p");
  info.textContent = `${room.member_count} membre${room.member_count > 1 ? "s" : ""} · par ${room.owner}`;
  const button = document.createElement("button");
  button.className = "button button-primary";
  button.type = "button";
  button.textContent = "→";
  button.setAttribute("aria-label", `Rejoindre ${room.name}`);
  button.addEventListener("click", () => joinRoom(room.id));
  card.append(top, name, info, button);
  return card;
}

$("#refresh-rooms").addEventListener("click", loadRooms);
$("#create-room-button").addEventListener("click", () => $("#create-dialog").showModal());
document.querySelectorAll("[data-create-room]").forEach(button =>
  button.addEventListener("click", () => $("#create-dialog").showModal())
);
$("#close-dialog").addEventListener("click", () => $("#create-dialog").close());

$("#create-form").addEventListener("submit", async event => {
  event.preventDefault();
  $("#create-error").textContent = "";
  try {
    const result = await api("/api/rooms", {
      method: "POST",
      body: JSON.stringify({
        name: $("#room-name-input").value.trim(),
        visibility: $("#room-visibility").value,
      }),
    });
    state.invite = result.invite;
    $("#create-dialog").close();
    $("#create-form").reset();
    await enterRoom(result.room);
  } catch (error) {
    $("#create-error").textContent = error.message;
  }
});

async function joinRoom(roomId, invite = null) {
  try {
    const result = await api(`/api/rooms/${encodeURIComponent(roomId)}/join`, {
      method: "POST",
      body: JSON.stringify({ invite }),
    });
    state.invite = invite;
    await enterRoom(result.room);
  } catch (error) {
    notify(error.message);
    await loadRooms();
  }
}

async function enterRoom(room) {
  state.room = room;
  $("#room-name").textContent = room.name;
  $("#stage-title").textContent = room.name;
  showView(roomView);
  $("#messages").replaceChildren();
  $("#member-list").replaceChildren();
  try {
    const { messages } = await api(`/api/rooms/${encodeURIComponent(room.id)}/messages`);
    messages.forEach(addMessage);
    connectRoomSocket(room.id);
  } catch (error) {
    notify(error.message);
    showView(dashboardView);
  }
}

function connectRoomSocket(roomId) {
  if (state.socket) state.socket.close();
  const protocol = location.protocol === "https:" ? "wss:" : "ws:";
  const socket = new WebSocket(`${protocol}//${location.host}/ws/rooms/${encodeURIComponent(roomId)}`);
  state.socket = socket;
  socket.addEventListener("open", () => notify("Connecté au salon."));
  socket.addEventListener("message", event => {
    let data;
    try { data = JSON.parse(event.data); } catch { return; }
    handleRoomEvent(data);
  });
  socket.addEventListener("close", event => {
    if (state.socket !== socket || !state.room) return;
    if (event.code === 4401 || event.code === 4403) {
      notify("Session expirée ou accès refusé.");
      showView(dashboardView);
      return;
    }
    notify("Connexion au salon interrompue.");
  });
}

function handleRoomEvent(data) {
  if (data.type === "presence") {
    state.roster = data.peers || [];
    renderRoster();
  } else if (data.type === "peer_joined") {
    if (!state.roster.some(peer => peer.id === data.peer.id)) state.roster.push(data.peer);
    renderRoster();
    if (state.localStream) createOffer(data.peer.id).catch(() => notify("Impossible d’établir l’appel."));
  } else if (data.type === "peer_left") {
    state.roster = data.peers || state.roster.filter(peer => peer.id !== data.peer.id);
    closePeer(data.peer.id);
    renderRoster();
  } else if (data.type === "chat") {
    addMessage(data.message);
  } else if (data.type === "signal") {
    receiveSignal(data.from.id, data.signal).catch(() => notify("La connexion vidéo a échoué."));
  } else if (data.type === "media") {
    setSharedMedia(data.url);
    notify(`${data.by} a partagé une vidéo.`);
  } else if (data.type === "media_state") {
    setSharedMedia(data.url, { position: data.position, action: data.is_playing ? "play" : "pause" });
  } else if (data.type === "playback") {
    applyPlayback(data.position, data.action);
  } else if (data.type === "error") {
    notify(data.message || "Le salon n’a pas pu traiter cette action.");
  }
}

function renderRoster() {
  const list = $("#member-list");
  list.replaceChildren();
  state.roster.forEach(peer => {
    const chip = document.createElement("span");
    chip.className = "member-chip";
    const avatar = document.createElement("span");
    avatar.className = "member-avatar";
    avatar.textContent = peer.name.slice(0, 1).toUpperCase();
    const name = document.createElement("span");
    name.textContent = peer.name + (peer.id === state.user?.id ? " · toi" : "");
    chip.append(avatar, name);
    list.append(chip);
  });
  const count = state.roster.length;
  $("#member-count").textContent = String(count);
  $("#online-count").textContent = `${count} en ligne`;
}

function addMessage(message) {
  if (!message || !message.body) return;
  const container = $("#messages");
  const item = document.createElement("article");
  item.className = `message${message.user_id === state.user?.id ? " mine" : ""}`;
  const meta = document.createElement("div");
  meta.className = "message-meta";
  const name = document.createElement("span");
  name.textContent = message.user_id === state.user?.id ? "Toi" : message.name;
  const time = document.createElement("time");
  const parsed = new Date(message.created_at);
  time.textContent = Number.isNaN(parsed.getTime()) ? "" : parsed.toLocaleTimeString("fr-FR", { hour: "2-digit", minute: "2-digit" });
  meta.append(name, time);
  const body = document.createElement("p");
  const urlPattern = /https?:\/\/[^\s<>"']+/gi;
  let position = 0;
  for (const match of message.body.matchAll(urlPattern)) {
    const rawUrl = match[0];
    const cleanUrl = rawUrl.replace(/[),.!?;:]+$/, "");
    const start = match.index;
    body.append(document.createTextNode(message.body.slice(position, start)));
    if (validWebUrl(cleanUrl)) {
      const link = document.createElement("a");
      link.href = cleanUrl;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      link.textContent = cleanUrl;
      body.append(link);
      body.append(document.createTextNode(rawUrl.slice(cleanUrl.length)));
    } else {
      body.append(document.createTextNode(rawUrl));
    }
    position = start + rawUrl.length;
  }
  body.append(document.createTextNode(message.body.slice(position)));
  item.append(meta, body);
  container.append(item);
  container.scrollTop = container.scrollHeight;
}

$("#chat-form").addEventListener("submit", event => {
  event.preventDefault();
  const input = $("#chat-input");
  const body = input.value.trim();
  if (!body) return;
  if (state.socket?.readyState !== WebSocket.OPEN) {
    notify("La connexion au salon n’est pas disponible.");
    return;
  }
  state.socket.send(JSON.stringify({ type: "chat", body }));
  input.value = "";
});

function sendSocket(data) {
  if (state.socket?.readyState !== WebSocket.OPEN) throw new Error("Connexion au salon perdue.");
  state.socket.send(JSON.stringify(data));
}

async function ensureMedia() {
  if (!navigator.mediaDevices?.getUserMedia) throw new Error("La caméra nécessite HTTPS ou localhost et un navigateur compatible.");
  if (!state.localStream) {
    state.localStream = await navigator.mediaDevices.getUserMedia({ audio: true, video: true });
    $("#local-video").srcObject = state.localStream;
    $("#local-video").classList.remove("hidden");
    $("#stage-empty").classList.add("hidden");
    $("#mic-button").disabled = false;
    $("#camera-button").disabled = false;
    $("#call-button").textContent = "✓ Appel en cours";
  }
  return state.localStream;
}

function makePeerConnection(userId) {
  if (state.connections.has(userId)) return state.connections.get(userId);
  const connection = new RTCPeerConnection({
    iceServers: [{ urls: "stun:stun.l.google.com:19302" }],
  });
  state.connections.set(userId, connection);
  state.pendingCandidates.set(userId, []);
  if (state.localStream) {
    state.localStream.getTracks().forEach(track => connection.addTrack(track, state.localStream));
  }
  connection.addEventListener("icecandidate", event => {
    if (event.candidate) {
      try { sendSocket({ type: "signal", to: userId, signal: { candidate: event.candidate } }); } catch { /* The peer can retry on reconnect. */ }
    }
  });
  connection.addEventListener("track", event => {
    let remote = document.querySelector(`[data-peer-video="${CSS.escape(userId)}"]`);
    if (!remote) {
      remote = document.createElement("video");
      remote.autoplay = true;
      remote.playsInline = true;
      remote.dataset.peerVideo = userId;
      $("#remote-grid").append(remote);
    }
    remote.srcObject = event.streams[0];
    $("#stage-empty").classList.add("hidden");
  });
  connection.addEventListener("connectionstatechange", () => {
    if (["failed", "closed"].includes(connection.connectionState)) closePeer(userId);
  });
  return connection;
}

async function createOffer(userId) {
  const connection = makePeerConnection(userId);
  const offer = await connection.createOffer();
  await connection.setLocalDescription(offer);
  sendSocket({ type: "signal", to: userId, signal: { description: connection.localDescription } });
}

async function flushCandidates(userId, connection) {
  const pending = state.pendingCandidates.get(userId) || [];
  for (const candidate of pending) await connection.addIceCandidate(candidate);
  state.pendingCandidates.set(userId, []);
}

async function receiveSignal(userId, signal) {
  const connection = makePeerConnection(userId);
  if (signal.description) {
    await ensureMedia();
    await connection.setRemoteDescription(signal.description);
    await flushCandidates(userId, connection);
    if (signal.description.type === "offer") {
      const answer = await connection.createAnswer();
      await connection.setLocalDescription(answer);
      sendSocket({ type: "signal", to: userId, signal: { description: connection.localDescription } });
    }
  } else if (signal.candidate) {
    if (connection.remoteDescription) await connection.addIceCandidate(signal.candidate);
    else state.pendingCandidates.get(userId)?.push(signal.candidate);
  }
}

function closePeer(userId) {
  state.connections.get(userId)?.close();
  state.connections.delete(userId);
  state.pendingCandidates.delete(userId);
  document.querySelector(`[data-peer-video="${CSS.escape(userId)}"]`)?.remove();
  if (!$("#remote-grid").children.length && !state.localStream) $("#stage-empty").classList.remove("hidden");
}

$("#call-button").addEventListener("click", async () => {
  try {
    await ensureMedia();
    const peers = state.roster.filter(peer => peer.id !== state.user.id);
    if (!peers.length) notify("Caméra et micro activés. Invite quelqu’un pour démarrer l’appel !");
    await Promise.all(peers.map(peer => createOffer(peer.id)));
  } catch (error) {
    notify(error.message || "Accès à la caméra refusé.");
  }
});

$("#mic-button").addEventListener("click", () => {
  const track = state.localStream?.getAudioTracks()[0];
  if (!track) return;
  track.enabled = !track.enabled;
  $("#mic-button").textContent = track.enabled ? "🎙 Micro" : "🔇 Micro coupé";
});
$("#camera-button").addEventListener("click", () => {
  const track = state.localStream?.getVideoTracks()[0];
  if (!track) return;
  track.enabled = !track.enabled;
  $("#camera-button").textContent = track.enabled ? "▣ Caméra" : "▧ Caméra coupée";
});

function validWebUrl(value) {
  try {
    const url = new URL(value);
    return ["https:", "http:"].includes(url.protocol) && !url.username && !url.password;
  } catch {
    return false;
  }
}

function validMediaUrl(value) {
  if (!validWebUrl(value)) return false;
  try {
    return /\.(mp4|webm)$/i.test(new URL(value).pathname);
  } catch {
    return false;
  }
}

function setSharedMedia(url, playback = null) {
  if (!validMediaUrl(url)) return;
  const video = $("#shared-video");
  video.src = url;
  video.classList.remove("hidden");
  $("#stage-empty").classList.add("hidden");
  if (playback) {
    video.addEventListener("loadedmetadata", () => applyPlayback(playback.position, playback.action), { once: true });
  }
}

function applyPlayback(position, action) {
  const video = $("#shared-video");
  const sync = () => {
    if (Number.isFinite(position) && Math.abs(video.currentTime - position) > 2) {
      video.currentTime = position;
    }
    if (action === "pause") video.pause();
    else if (action === "play") video.play().catch(() => {});
  };
  if (video.readyState >= 1) sync();
  else video.addEventListener("loadedmetadata", sync, { once: true });
}

$("#shared-video").addEventListener("play", () => {
  if (state.socket?.readyState === WebSocket.OPEN) {
    sendSocket({ type: "playback", action: "play", position: $("#shared-video").currentTime });
  }
});
let lastPlaybackSync = 0;
$("#shared-video").addEventListener("timeupdate", () => {
  if (state.socket?.readyState !== WebSocket.OPEN || $("#shared-video").paused) return;
  const now = Date.now();
  if (now - lastPlaybackSync < 5000) return;
  lastPlaybackSync = now;
  sendSocket({ type: "playback_sync", position: $("#shared-video").currentTime });
});
$("#shared-video").addEventListener("pause", () => {
  if (state.socket?.readyState === WebSocket.OPEN) {
    sendSocket({ type: "playback", action: "pause", position: $("#shared-video").currentTime });
  }
});

$("#media-form").addEventListener("submit", event => {
  event.preventDefault();
  const url = $("#media-url").value.trim();
  if (!validWebUrl(url)) {
    notify("Entre un lien HTTP ou HTTPS valide.");
    return;
  }
  try {
    if (validMediaUrl(url)) {
      sendSocket({ type: "media", url });
      setSharedMedia(url);
      notify("Vidéo directe partagée avec le salon.");
    } else {
      sendSocket({ type: "link", url });
      $("#media-url").value = "";
      notify("Lien envoyé dans la discussion. Chacun peut l’ouvrir dans un nouvel onglet.");
    }
  } catch (error) {
    notify(error.message);
  }
});

$("#invite-button").addEventListener("click", async () => {
  if (!state.room) return;
  if (state.room.visibility === "private" && !state.invite) {
    try {
      const result = await api(`/api/rooms/${encodeURIComponent(state.room.id)}/invite`, {
        method: "POST",
        body: "{}",
      });
      state.invite = result.invite;
    } catch (error) {
      notify(error.message);
      return;
    }
  }
  const url = new URL("/", state.shareBaseUrl || location.origin);
  url.searchParams.set("room", state.room.id);
  if (state.invite) url.searchParams.set("invite", state.invite);
  $("#invite-url").value = url.toString();
  const localHosts = new Set(["localhost", "127.0.0.1", "::1"]);
  const shareHelp = $("#share-help");
  if (localHosts.has(url.hostname) || url.hostname.endsWith(".localhost")) {
    shareHelp.textContent = "Ce lien utilise l’adresse locale de cet ordinateur. Il fonctionne ici, mais tes amis ne pourront pas l’ouvrir depuis leurs appareils. Configure une adresse publique après avoir déployé Tatou.";
    shareHelp.classList.add("warning");
  } else {
    shareHelp.textContent = state.room.visibility === "private"
      ? "Toute personne ayant ce lien et un compte Tatou peut rejoindre ce salon privé."
      : "Toute personne ayant un compte Tatou peut rejoindre ce salon public.";
    shareHelp.classList.remove("warning");
  }
  $("#native-share-button").classList.toggle("hidden", typeof navigator.share !== "function");
  $("#share-dialog").showModal();
});

$("#close-share-dialog").addEventListener("click", () => $("#share-dialog").close());

$("#copy-invite-button").addEventListener("click", async () => {
  const input = $("#invite-url");
  try {
    if (!navigator.clipboard?.writeText) throw new Error("Clipboard API unavailable");
    await navigator.clipboard.writeText(input.value);
    notify("Lien d’invitation copié !");
  } catch {
    input.focus();
    input.select();
    const copied = document.execCommand("copy");
    notify(copied ? "Lien copié !" : "Lien sélectionné : copie-le avec Ctrl+C.");
  }
});

$("#native-share-button").addEventListener("click", async () => {
  try {
    await navigator.share({
      title: `Rejoins ${state.room.name} sur Tatou`,
      text: "On se retrouve dans notre salon Tatou !",
      url: $("#invite-url").value,
    });
  } catch (error) {
    if (error.name !== "AbortError") notify("Le partage a échoué. Copie le lien à la place.");
  }
});

function cleanupRoom() {
  if (state.socket) {
    state.socket.close();
    state.socket = null;
  }
  state.connections.forEach(connection => connection.close());
  state.connections.clear();
  state.pendingCandidates.clear();
  if (state.localStream) state.localStream.getTracks().forEach(track => track.stop());
  state.localStream = null;
  $("#local-video").srcObject = null;
  $("#local-video").classList.add("hidden");
  $("#remote-grid").replaceChildren();
  $("#shared-video").pause();
  $("#shared-video").removeAttribute("src");
  $("#shared-video").load();
  $("#shared-video").classList.add("hidden");
  $("#stage-empty").classList.remove("hidden");
  $("#call-button").textContent = "◉  Lancer un appel";
  $("#mic-button").disabled = true;
  $("#camera-button").disabled = true;
  $("#mic-button").textContent = "🎙 Micro";
  $("#camera-button").textContent = "▣ Caméra";
  state.roster = [];
  state.room = null;
  state.invite = null;
}

$("#back-button").addEventListener("click", async () => {
  cleanupRoom();
  showView(dashboardView);
  await loadRooms();
});
$("#leave-room-button").addEventListener("click", async () => {
  cleanupRoom();
  showView(dashboardView);
  await loadRooms();
});

async function boot() {
  $("#empty-rooms").classList.add("hidden");
  try {
    const config = await api("/api/config");
    state.shareBaseUrl = config.share_base_url;
  } catch (error) {
    notify(`Configuration de partage indisponible : ${error.message}`);
  }
  try {
    const result = await api("/api/me");
    setUser(result.user);
    await openDashboard();
  } catch {
    $("#user-nav").classList.add("hidden");
    showView(authView);
  }
}

boot();
