(() => {
  const state = {
    me: null,
    chats: [],
    activePeerId: null,
    activePeer: null,
    messages: [],
    hasMore: false,
    tab: "chats",
    chatFilter: "all",
    topics: [],
    activeTopicId: null,
    showTopics: true,
    replyTo: null, // { msg_id, text }
    editingMsg: null, // { msg_id, text }
    pendingFile: null,
    sse: null,
    typingTimers: {},
    openAbort: null,
    chatCache: {},
    topicsCache: {},
    fm: {
      setup: null,
      cwd: "",
      listing: null,
      showHidden: null,
      sortBy: "name",
      sortDir: "asc",
      query: "",
      viewMode: null, // null -> follow setup/device auto
      setupOpen: false,
      selected: new Set(),
      clipboard: null, // { mode: "copy"|"move", paths: [...] }
    },
  };

  const $ = (id) => document.getElementById(id);
  const avatarColors = ["#3d648c", "#5a68a5", "#7a5396", "#2f7d6d", "#96584b", "#3f7a47", "#8c6d32"];

  function colorFor(id) {
    return avatarColors[Math.abs(Number(id) || 0) % avatarColors.length];
  }

  function initials(name) {
    const s = (name || "?").trim();
    if (s === "Saved Messages") return "🔖";
    const parts = s.split(/\s+/);
    return (parts[0]?.[0] || "?") + (parts[1]?.[0] || "");
  }

  function fmtShortTime(ts) {
    if (!ts) return "";
    const d = new Date(ts * 1000);
    const now = new Date();
    if (d.toDateString() === now.toDateString()) {
      return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
    }
    return d.toLocaleDateString([], { month: "short", day: "numeric" });
  }

  function fmtDateDay(ts) {
    if (!ts) return "";
    return new Date(ts * 1000).toLocaleDateString([], { weekday: "short", month: "short", day: "numeric", year: "numeric" });
  }

  function fmtClock(ts) {
    if (!ts) return "";
    return new Date(ts * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  }

  function toast(msg) {
    const el = $("toast");
    el.textContent = msg;
    el.classList.remove("hidden");
    clearTimeout(toast._t);
    toast._t = setTimeout(() => el.classList.add("hidden"), 2800);
  }

  async function api(url, opts = {}) {
    const res = await fetch(url, opts);
    if (res.status === 401) {
      $("auth-modal").classList.remove("hidden");
      throw new Error("Unauthorized");
    }
    const ctype = res.headers.get("content-type") || "";
    if (ctype.includes("application/json")) {
      const data = await res.json();
      if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
      return data;
    }
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    return res;
  }

  function setAvatar(el, peerId, label) {
    el.innerHTML = "";
    el.style.background = colorFor(peerId);
    if (peerId === state.me?.id) {
      el.textContent = "🔖";
      return;
    }
    const span = document.createElement("span");
    span.textContent = initials(label).toUpperCase();
    el.appendChild(span);
    const img = document.createElement("img");
    img.src = `/api/avatar/${peerId}`;
    img.alt = "";
    img.onload = () => {
      el.innerHTML = "";
      el.appendChild(img);
    };
    img.onerror = () => img.remove();
  }

  async function loadMe() {
    const data = await api("/api/me");
    state.me = data;
    $("me-name").textContent = data.name || "Telegram Personal";
    $("me-sub").textContent = `${data.online ? "Online" : "Archive Offline"} · ${data.stats.total} msgs`;
    const dot = $("conn-dot");
    dot.classList.toggle("online", !!data.online);
    dot.classList.toggle("offline", !data.online);
    dot.title = data.online ? "Connected to Telegram" : "Offline archive mode";
    $("empty-stats").textContent =
      `${data.stats.peers} chats · ${data.stats.total} msgs · ${data.stats.view_once} view-once · ${data.stats.deleted} deleted`;
  }

  async function loadChats(refresh = false) {
    const data = await api(`/api/chats${refresh ? "?refresh=1" : ""}`);
    state.chats = data.chats || [];
    if (state.tab === "chats") renderChats();
  }

  function renderChats(filter = $("global-search").value.trim().toLowerCase()) {
    const list = $("sidebar-list");
    list.innerHTML = "";
    const typeFilter = state.chatFilter || "all";
    const filtered = state.chats.filter((c) => {
      if (typeFilter === "user" && c.chat_type && !["user", "saved", "bot"].includes(c.chat_type)) return false;
      if (typeFilter === "group" && c.chat_type !== "group") return false;
      if (typeFilter === "channel" && c.chat_type !== "channel") return false;
      if (!filter) return true;
      return (
        (c.label || "").toLowerCase().includes(filter) ||
        (c.username || "").toLowerCase().includes(filter) ||
        String(c.peer_id).includes(filter)
      );
    });
    if (!filtered.length) {
      list.innerHTML = `<div class="feed-item muted">No chats found.</div>`;
      return;
    }
    for (const c of filtered) {
      const item = document.createElement("div");
      item.className = `chat-item${c.peer_id === state.activePeerId ? " active" : ""}`;
      item.onclick = () => openChat(c.peer_id);

      const av = document.createElement("div");
      av.className = "avatar";
      setAvatar(av, c.peer_id, c.label);

      const meta = document.createElement("div");
      meta.className = "chat-meta";

      const top = document.createElement("div");
      top.className = "chat-row-top";
      const name = document.createElement("div");
      name.className = "chat-name";
      const typeIcon = c.is_forum ? "#️⃣ " : (c.chat_type === "group" ? "👥 " : (c.chat_type === "channel" ? "📢 " : (c.chat_type === "bot" ? "🤖 " : "")));
      name.textContent = typeIcon + c.label;
      if (c.is_ignored) name.innerHTML += ` <span class="mini-flag">🔇</span>`;
      const tm = document.createElement("div");
      tm.className = "chat-time";
      tm.textContent = fmtShortTime(c.last_date);
      top.append(name, tm);

      const bot = document.createElement("div");
      bot.className = "chat-row-bot";
      const prev = document.createElement("div");
      prev.className = "chat-preview";
      let ptxt = c.last_text || (c.last_media_type ? `[${c.last_media_type}]` : "No messages");
      if (c.last_out && !c.is_saved_messages) ptxt = `You: ${ptxt}`;
      else if (c.chat_type === "group" && c.last_sender_name) ptxt = `${c.last_sender_name}: ${ptxt}`;
      prev.textContent = ptxt;
      bot.appendChild(prev);

      if (c.unread_count > 0) {
        const badge = document.createElement("span");
        badge.className = "unread-badge";
        badge.textContent = c.unread_count;
        bot.appendChild(badge);
      }

      meta.append(top, bot);
      item.append(av, meta);
      list.appendChild(item);
    }
  }

  async function loadSidebarFeed(tab) {
    const list = $("sidebar-list");
    list.innerHTML = `<div class="feed-item muted">Loading...</div>`;
    if (tab === "deleted" || tab === "vo") {
      const data = await api(`/api/${tab}`);
      renderMessageFeed(data.messages || [], tab === "deleted" ? "No deleted messages." : "No view-once media captured yet.");
    } else if (tab === "edits") {
      const data = await api("/api/edits");
      list.innerHTML = "";
      const edits = data.edits || [];
      if (!edits.length) {
        list.innerHTML = `<div class="feed-item muted">No edits recorded yet.</div>`;
        return;
      }
      for (const ed of edits) {
        const div = document.createElement("div");
        div.className = "feed-item";
        div.onclick = () => openChat(ed.peer_id, ed.msg_id);
        div.innerHTML = `
          <div class="feed-top"><span>✏️ ${esc(ed.peer)}</span><span>${fmtShortTime(ed.edited_at)}</span></div>
          <div class="feed-body"><span class="muted">${esc(ed.old_text || "[empty]")}</span> → ${esc(ed.new_text || "[empty]")}</div>
        `;
        list.appendChild(div);
      }
    }
  }

  function renderMessageFeed(msgs, emptyMsg) {
    const list = $("sidebar-list");
    list.innerHTML = "";
    if (!msgs.length) {
      list.innerHTML = `<div class="feed-item muted">${esc(emptyMsg)}</div>`;
      return;
    }
    for (const m of msgs) {
      const div = document.createElement("div");
      div.className = "feed-item";
      div.onclick = () => openChat(m.peer_id, m.msg_id);
      const flags = `${m.is_deleted ? "🗑 " : ""}${m.is_view_once ? "👁 " : ""}${m.edit_count ? "✏️ " : ""}`;
      const body = m.text || (m.media_type ? `[${m.media_type}]` : "[empty]");
      div.innerHTML = `
        <div class="feed-top"><span>${flags}${esc(m.peer)}</span><span>${fmtShortTime(m.date)}</span></div>
        <div class="feed-body">${esc(body.slice(0, 140))}</div>
        <div class="feed-sub">msg #${m.msg_id}</div>
      `;
      list.appendChild(div);
    }
  }

  async function runArchiveSearch(query) {
    const list = $("sidebar-list");
    list.innerHTML = `<div class="feed-item muted">Searching archive...</div>`;
    const data = await api(`/api/search?q=${encodeURIComponent(query)}`);
    renderMessageFeed(data.results || [], `No archive matches for "${query}".`);
  }

  function topicHexColor(intColor) {
    if (!intColor) return "#55a4ff";
    return "#" + Number(intColor).toString(16).padStart(6, "0");
  }

  function renderTopics() {
    const drawer = $("topics-drawer");
    const list = $("topics-list");
    const isForum = !!state.activePeer?.is_forum;
    $("btn-toggle-topics").classList.toggle("hidden", !isForum);
    drawer.classList.toggle("hidden", !isForum || !state.showTopics);
    if (!isForum) return;

    list.innerHTML = "";
    const allItem = document.createElement("div");
    allItem.className = `topic-item${state.activeTopicId === null ? " active" : ""}`;
    allItem.onclick = () => selectTopic(null);
    allItem.innerHTML = `
      <div class="topic-dot" style="background:#3d648c">✦</div>
      <div class="topic-meta">
        <div class="topic-title-row"><span class="topic-title">All Messages</span></div>
        <div class="topic-prev">Unified group feed</div>
      </div>
    `;
    list.appendChild(allItem);

    for (const t of state.topics) {
      const item = document.createElement("div");
      item.className = `topic-item${state.activeTopicId === t.topic_id ? " active" : ""}`;
      item.onclick = () => selectTopic(t.topic_id);
      const flags = `${t.pinned ? "📌 " : ""}${t.closed ? "🔒 " : ""}`;
      item.innerHTML = `
        <div class="topic-dot" style="background:${topicHexColor(t.icon_color)}">#</div>
        <div class="topic-meta">
          <div class="topic-title-row">
            <span class="topic-title">${flags}${esc(t.title)}</span>
            ${t.unread_count > 0 ? `<span class="topic-badge">${t.unread_count}</span>` : ""}
          </div>
          <div class="topic-prev">${esc(t.last_text || "No messages")}</div>
        </div>
      `;
      list.appendChild(item);
    }
  }

  function cacheKey(peerId, topicId = null) {
    return `${peerId}:${topicId === null || topicId === undefined ? "all" : topicId}`;
  }

  function applyCachedChat(peerId, topicId) {
    const c = state.chatCache[cacheKey(peerId, topicId)];
    if (!c) return false;
    state.activePeer = c.peer;
    state.messages = c.messages;
    state.hasMore = c.hasMore;
    $("chat-title").textContent = c.peer.label;
    setAvatar($("chat-avatar"), peerId, c.peer.label);
    const muteBtn = $("btn-mute-chat");
    muteBtn.textContent = c.peer.is_ignored ? "Unmute" : "Mute";
    muteBtn.classList.toggle("active", !!c.peer.is_ignored);
    updateChatSubtitle();
    renderMessages(true);
    return true;
  }

  async function selectTopic(topicId) {
    const peerId = state.activePeerId;
    if (!peerId) return;
    if (state.openAbort) state.openAbort.abort();
    const ctrl = new AbortController();
    state.openAbort = ctrl;

    state.activeTopicId = topicId;
    renderTopics();
    updateChatSubtitle();

    const hadCache = applyCachedChat(peerId, topicId);
    if (!hadCache) {
      $("messages-list").innerHTML = `<div class="date-sep">Loading messages...</div>`;
      $("load-older-wrap").classList.add("hidden");
    }

    if (window.innerWidth <= 900) {
      state.showTopics = false;
      renderTopics();
    }

    try {
      const q = topicId !== null ? `&topic_id=${topicId}` : "";
      const data = await api(`/api/chats/${peerId}/messages?limit=60${q}`, { signal: ctrl.signal });
      if (state.activePeerId !== peerId || state.activeTopicId !== topicId) return;
      state.activePeer = data.peer;
      state.messages = data.messages || [];
      state.hasMore = !!data.has_more;
      state.chatCache[cacheKey(peerId, topicId)] = {
        peer: data.peer,
        messages: state.messages,
        hasMore: state.hasMore,
      };
      updateChatSubtitle();
      renderMessages(!hadCache);
    } catch (err) {
      if (err.name !== "AbortError") toast(`Failed loading topic: ${err.message}`);
    }
  }

  async function openChat(peerId, highlightMsgId = null, topicId = null) {
    if (state.openAbort) state.openAbort.abort();
    const ctrl = new AbortController();
    state.openAbort = ctrl;

    const samePeer = state.activePeerId === peerId;
    state.activePeerId = peerId;
    const knownChat = state.chats.find((c) => c.peer_id === peerId);

    if (!samePeer) {
      state.activeTopicId = topicId;
      state.topics = state.topicsCache[peerId] || [];
      state.showTopics = true;
    } else if (topicId !== null) {
      state.activeTopicId = topicId;
    }

    clearBanner();
    const wasChatOpen = $("app").classList.contains("chat-open");
    $("app").classList.add("chat-open");
    if (!wasChatOpen && window.innerWidth <= 760 && window.history?.pushState) {
      history.pushState({ tgView: "chat" }, "");
    }
    $("empty-state").classList.add("hidden");
    $("chat-view").classList.remove("hidden");
    if (state.tab === "chats") renderChats();

    // Instant paint from known chat header & client cache before network completes
    if (knownChat) {
      state.activePeer = state.activePeer && samePeer ? state.activePeer : { ...knownChat };
      $("chat-title").textContent = knownChat.label;
      setAvatar($("chat-avatar"), peerId, knownChat.label);
      const muteBtn = $("btn-mute-chat");
      muteBtn.textContent = knownChat.is_ignored ? "Unmute" : "Mute";
      muteBtn.classList.toggle("active", !!knownChat.is_ignored);
    }

    // If we know this is a forum and haven't picked a topic yet, load topics first so we only fetch messages once
    if (knownChat?.is_forum && state.activeTopicId === null && !highlightMsgId) {
      if (!state.topics.length) {
        try {
          const tdata = await api(`/api/chats/${peerId}/topics`, { signal: ctrl.signal });
          if (state.activePeerId !== peerId) return;
          state.topics = tdata.topics || [];
          state.topicsCache[peerId] = state.topics;
        } catch (err) {
          if (err.name === "AbortError") return;
          state.topics = [];
        }
      }
      if (state.topics.length > 0) {
        state.activeTopicId = state.topics[0].topic_id;
      }
    }

    renderTopics();
    updateChatSubtitle();

    const hadCache = applyCachedChat(peerId, state.activeTopicId);
    if (!hadCache) {
      $("messages-list").innerHTML = `<div class="date-sep">Loading messages...</div>`;
      $("load-older-wrap").classList.add("hidden");
    }

    try {
      const q = state.activeTopicId !== null ? `&topic_id=${state.activeTopicId}` : "";
      const data = await api(`/api/chats/${peerId}/messages?limit=60${q}`, { signal: ctrl.signal });
      if (state.activePeerId !== peerId) return;

      state.activePeer = data.peer;
      state.messages = data.messages || [];
      state.hasMore = !!data.has_more;
      state.chatCache[cacheKey(peerId, state.activeTopicId)] = {
        peer: data.peer,
        messages: state.messages,
        hasMore: state.hasMore,
      };

      $("chat-title").textContent = data.peer.label;
      setAvatar($("chat-avatar"), peerId, data.peer.label);
      const muteBtn = $("btn-mute-chat");
      muteBtn.textContent = data.peer.is_ignored ? "Unmute" : "Mute";
      muteBtn.classList.toggle("active", !!data.peer.is_ignored);

      if (data.peer.is_forum && !state.topics.length) {
        const tdata = await api(`/api/chats/${peerId}/topics`, { signal: ctrl.signal });
        if (state.activePeerId !== peerId) return;
        state.topics = tdata.topics || [];
        state.topicsCache[peerId] = state.topics;
      }

      renderTopics();
      updateChatSubtitle();
      renderMessages(!hadCache || !!highlightMsgId);
      if (highlightMsgId) scrollToMessage(highlightMsgId);

      api(`/api/chats/${peerId}/read`, { method: "POST" }).catch(() => {});
    } catch (err) {
      if (err.name !== "AbortError") toast(`Failed loading chat: ${err.message}`);
    }
  }

  function updateChatSubtitle() {
    const sub = $("chat-subtitle");
    if (!state.activePeer) return;
    if (state.typingTimers[state.activePeerId]) {
      sub.textContent = "typing...";
      sub.classList.add("typing");
      return;
    }
    sub.classList.remove("typing");
    const parts = [];
    if (state.activePeer.is_forum && state.activeTopicId !== null) {
      const t = state.topics.find((x) => x.topic_id === state.activeTopicId);
      if (t) parts.push(`# ${t.title}`);
    }
    if (state.activePeer.username) parts.push(`@${state.activePeer.username}`);
    if (state.activePeer.status_text) parts.push(state.activePeer.status_text);
    else parts.push(`id: ${state.activePeerId}`);
    sub.textContent = parts.join(" · ");
  }

  function renderMessages(scrollBottom = false) {
    const list = $("messages-list");
    list.innerHTML = "";
    $("load-older-wrap").classList.toggle("hidden", !state.hasMore);

    let lastDay = "";
    for (const m of state.messages) {
      const day = fmtDateDay(m.date);
      if (day && day !== lastDay) {
        const sep = document.createElement("div");
        sep.className = "date-sep";
        sep.textContent = day;
        list.appendChild(sep);
        lastDay = day;
      }
      list.appendChild(buildMessageEl(m));
    }

    if (scrollBottom) {
      const sc = $("messages-scroll");
      sc.scrollTop = sc.scrollHeight;
    }
  }

  function buildMessageEl(m) {
    const row = document.createElement("div");
    row.className = `msg-row ${m.out ? "out" : "in"}${m.is_deleted ? " deleted" : ""}`;
    row.dataset.msgId = m.msg_id;

    // Hover actions
    const acts = document.createElement("div");
    acts.className = "msg-actions";
    const mkAct = (label, fn) => {
      const b = document.createElement("button");
      b.className = "msg-act-btn";
      b.textContent = label;
      b.onclick = (ev) => { ev.stopPropagation(); fn(); };
      return b;
    };
    acts.appendChild(mkAct("Reply", () => setReply(m)));
    if (m.out && !m.is_deleted && m.text) {
      acts.appendChild(mkAct("Edit", () => setEdit(m)));
    }
    acts.appendChild(mkAct("Save", () => forwardToSaved(m)));
    if (!m.is_deleted) {
      acts.appendChild(mkAct("Del", () => deleteMessage(m)));
    }
    row.appendChild(acts);

    const bubble = document.createElement("div");
    bubble.className = "bubble";
    bubble.onclick = (ev) => {
      if (ev.target.closest("a, button, img, video, audio, .reply-quote, .badge.edit")) return;
      const wasOpen = row.classList.contains("actions-open");
      document.querySelectorAll(".msg-row.actions-open").forEach((r) => r.classList.remove("actions-open"));
      if (!wasOpen) row.classList.add("actions-open");
    };

    // Sender name inside group chats
    if (!m.out && m.sender_name && state.activePeer?.chat_type === "group") {
      const sn = document.createElement("div");
      sn.className = "sender-name";
      sn.style.color = colorFor(m.sender_id || m.peer_id);
      sn.textContent = m.sender_name;
      bubble.appendChild(sn);
    }

    // Badges
    if (m.is_view_once || m.is_deleted || m.edit_count > 0) {
      const badges = document.createElement("div");
      badges.className = "msg-badges";
      if (m.is_view_once) badges.innerHTML += `<span class="badge vo">👁 View-Once</span>`;
      if (m.is_deleted) badges.innerHTML += `<span class="badge del">🗑 Deleted</span>`;
      if (m.edit_count > 0) {
        const eb = document.createElement("span");
        eb.className = "badge edit";
        eb.textContent = `✏️ Edited${m.edit_count > 1 ? ` ×${m.edit_count}` : ""}`;
        eb.onclick = () => showEditHistory(m);
        badges.appendChild(eb);
      }
      bubble.appendChild(badges);
    }

    // Reply quote
    if (m.reply_preview) {
      const rq = document.createElement("div");
      rq.className = "reply-quote";
      rq.onclick = () => scrollToMessage(m.reply_preview.msg_id);
      rq.innerHTML = `
        <div class="reply-quote-author">${m.reply_preview.out ? "You" : esc(m.reply_preview.peer)}</div>
        <div class="reply-quote-text">${esc(m.reply_preview.text || `[${m.reply_preview.media_type || "msg"}]`)}</div>
      `;
      bubble.appendChild(rq);
    }

    // Media
    if (m.media_type && m.media_type !== "webpage") {
      const mw = document.createElement("div");
      mw.className = "media-wrap";
      if (m.media_url) {
        if (m.media_type === "photo" || m.media_type === "sticker" || (m.media_type === "gif" && !m.media_url.endsWith(".mp4"))) {
          const img = document.createElement("img");
          img.className = "media-img";
          img.src = m.media_url;
          img.loading = "lazy";
          img.onclick = () => openLightbox(m.media_url);
          mw.appendChild(img);
        } else if (m.media_type === "video" || m.media_type === "video_note" || m.media_type === "gif") {
          const vid = document.createElement("video");
          vid.className = `media-video${m.media_type === "video_note" ? " round" : ""}`;
          vid.src = m.media_url;
          vid.controls = true;
          if (m.media_type === "gif") {
            vid.autoplay = true;
            vid.loop = true;
            vid.muted = true;
          }
          mw.appendChild(vid);
        } else if (m.media_type === "voice" || m.media_type === "audio") {
          const aud = document.createElement("audio");
          aud.className = "media-audio";
          aud.src = m.media_url;
          aud.controls = true;
          mw.appendChild(aud);
        } else {
          const a = document.createElement("a");
          a.className = "doc-card";
          a.href = m.media_url;
          a.download = m.media_name || "file";
          a.textContent = `📄 ${m.media_name || m.media_type}`;
          mw.appendChild(a);
        }
        if (m.media_persistent === false) {
          const metaRow = document.createElement("div");
          metaRow.className = "media-meta-row";
          const hrsLeft = m.media_expires_at
            ? Math.max(1, Math.ceil((m.media_expires_at - Date.now() / 1000) / 3600))
            : 24;
          const pill = document.createElement("span");
          pill.className = "temp-pill";
          pill.textContent = `⏳ Temp (${hrsLeft}h)`;
          const keepBtn = document.createElement("button");
          keepBtn.className = "keep-btn";
          keepBtn.textContent = "⬇ Download / Keep";
          keepBtn.onclick = (ev) => {
            ev.stopPropagation();
            downloadMsgMedia(m.peer_id, m.msg_id, true);
          };
          metaRow.append(pill, keepBtn);
          mw.appendChild(metaRow);
        }
      } else if (m.media_loading) {
        const sk = document.createElement("div");
        sk.className = "media-skeleton";
        sk.textContent = `⏳ Loading ${m.media_type}...`;
        mw.appendChild(sk);
      } else {
        const dl = document.createElement("button");
        dl.className = "pill-btn";
        dl.textContent = `⬇ Download ${m.media_type}`;
        dl.onclick = (ev) => {
          ev.stopPropagation();
          downloadMsgMedia(m.peer_id, m.msg_id, false);
        };
        mw.appendChild(dl);
      }
      bubble.appendChild(mw);
    }

    // Text with clickable URLs
    if (m.text) {
      const txt = document.createElement("div");
      txt.className = "msg-text";
      txt.innerHTML = linkify(esc(m.text));
      bubble.appendChild(txt);
    }

    const foot = document.createElement("div");
    foot.className = "msg-foot";
    foot.textContent = fmtClock(m.date);
    bubble.appendChild(foot);

    row.appendChild(bubble);
    return row;
  }

  function esc(s) {
    return String(s ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function linkify(escaped) {
    return escaped.replace(/(https?:\/\/[^\s<]+)/g, '<a href="$1" target="_blank" rel="noopener noreferrer">$1</a>');
  }

  function scrollToMessage(msgId) {
    const el = $("messages-list").querySelector(`[data-msg-id="${msgId}"]`);
    if (!el) return;
    el.scrollIntoView({ behavior: "smooth", block: "center" });
    el.classList.add("flash-highlight");
    setTimeout(() => el.classList.remove("flash-highlight"), 1400);
  }

  function setReply(m) {
    state.editingMsg = null;
    state.replyTo = m;
    $("banner-label").textContent = "Replying to";
    $("banner-preview").textContent = (m.text || `[${m.media_type || "message"}]`).slice(0, 80);
    $("composer-banner").classList.remove("hidden");
    $("msg-input").focus();
  }

  function setEdit(m) {
    state.replyTo = null;
    state.editingMsg = m;
    $("banner-label").textContent = `Editing msg #${m.msg_id}`;
    $("banner-preview").textContent = m.text.slice(0, 80);
    $("composer-banner").classList.remove("hidden");
    $("msg-input").value = m.text;
    $("msg-input").focus();
  }

  function clearBanner() {
    state.replyTo = null;
    state.editingMsg = null;
    $("composer-banner").classList.add("hidden");
  }

  function setPendingFile(file) {
    state.pendingFile = file;
    $("attach-name").textContent = `📎 ${file.name} (${Math.round(file.size / 1024)} KB)`;
    $("attach-preview").classList.remove("hidden");
  }

  function clearPendingFile() {
    state.pendingFile = null;
    $("file-input").value = "";
    $("attach-preview").classList.add("hidden");
  }

  async function sendMessage(ev) {
    ev.preventDefault();
    const peerId = state.activePeerId;
    if (!peerId) return;
    const input = $("msg-input");
    const text = input.value;

    if (state.editingMsg) {
      if (!text.trim()) return;
      const targetMsg = state.editingMsg;
      clearBanner();
      input.value = "";
      try {
        await api(`/api/chats/${peerId}/edit`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ msg_id: targetMsg.msg_id, text }),
        });
      } catch (err) {
        toast(`Edit failed: ${err.message}`);
      }
      return;
    }

    if (!text.trim() && !state.pendingFile) return;

    const replyId = state.replyTo?.msg_id || null;
    const file = state.pendingFile;
    input.value = "";
    input.style.height = "auto";
    clearBanner();
    clearPendingFile();

    try {
      let res;
      if (file) {
        const fd = new FormData();
        fd.append("file", file);
        fd.append("text", text);
        if (replyId) fd.append("reply_to", String(replyId));
        if (state.activeTopicId !== null) fd.append("topic_id", String(state.activeTopicId));
        res = await api(`/api/chats/${peerId}/send`, { method: "POST", body: fd });
      } else {
        res = await api(`/api/chats/${peerId}/send`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ text, reply_to: replyId, topic_id: state.activeTopicId }),
        });
      }
      if (res.message) upsertLiveMessage(res.message);
    } catch (err) {
      toast(`Send failed: ${err.message}`);
    }
  }

  async function deleteMessage(m) {
    if (!confirm(`Delete message #${m.msg_id} on Telegram? (Archive copy will still be kept)`)) return;
    try {
      await api(`/api/chats/${m.peer_id}/delete`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ msg_id: m.msg_id, revoke: true }),
      });
      toast("Deleted on Telegram (copy kept in archive)");
    } catch (err) {
      toast(`Delete failed: ${err.message}`);
    }
  }

  async function forwardToSaved(m) {
    try {
      await api(`/api/chats/${m.peer_id}/forward`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ msg_id: m.msg_id }),
      });
      toast("Saved to Saved Messages");
    } catch (err) {
      toast(`Forward failed: ${err.message}`);
    }
  }

  async function downloadMsgMedia(peerId, msgId, isKeep = false) {
    try {
      const res = await api(`/api/chats/${peerId}/download/${msgId}`, { method: "POST" });
      if (res.message) upsertLiveMessage(res.message, false);
      toast(isKeep ? "📌 Media saved permanently" : "📌 Media downloaded & saved");
    } catch (err) {
      toast(`Download failed: ${err.message}`);
    }
  }

  function showEditHistory(m) {
    $("info-modal-title").textContent = `Edit History · msg #${m.msg_id}`;
    const body = $("info-modal-body");
    body.innerHTML = "";
    for (const ed of m.edits || []) {
      const card = document.createElement("div");
      card.className = "row-card";
      card.style.flexDirection = "column";
      card.style.alignItems = "flex-start";
      card.innerHTML = `
        <div class="muted">${fmtDateDay(ed.edited_at)} ${fmtClock(ed.edited_at)}</div>
        <div><b>Before:</b> ${esc(ed.old_text || "[empty]")}</div>
        <div><b>After:</b> ${esc(ed.new_text || "[empty]")}</div>
      `;
      body.appendChild(card);
    }
    $("info-modal").classList.remove("hidden");
  }

  function patchMessageNode(msg) {
    const existingEl = $("messages-list").querySelector(`[data-msg-id="${msg.msg_id}"]`);
    const freshEl = buildMessageEl(msg);
    if (existingEl) {
      existingEl.replaceWith(freshEl);
      return true;
    }
    return false;
  }

  function updateSidebarPreviewInPlace(msg) {
    const c = state.chats.find((x) => x.peer_id === msg.peer_id);
    if (!c) {
      loadChats().catch(() => {});
      return;
    }
    c.last_date = msg.date;
    c.last_text = msg.text;
    c.last_media_type = msg.media_type;
    c.last_out = msg.out;
    c.last_sender_name = msg.sender_name;
    if (!msg.out && msg.peer_id !== state.activePeerId && msg.peer_id !== state.me?.id) {
      c.unread_count = (c.unread_count || 0) + 1;
    }
    if (state.tab === "chats") renderChats();
  }

  function upsertLiveMessage(msg, shouldScroll = true, isMediaReady = false) {
    if (!msg) return;
    if (!isMediaReady) updateSidebarPreviewInPlace(msg);

    // Update cached view if present
    const ck = cacheKey(msg.peer_id, state.activePeer?.is_forum ? (msg.topic_id ?? state.activeTopicId) : null);
    const cached = state.chatCache[ck];
    if (cached && cached.messages) {
      const cidx = cached.messages.findIndex((x) => x.msg_id === msg.msg_id);
      if (cidx >= 0) cached.messages[cidx] = msg;
      else if (!isMediaReady) cached.messages.push(msg);
    }

    if (msg.peer_id !== state.activePeerId) return;

    if (!isMediaReady && state.activePeer?.is_forum && msg.topic_id) {
      const t = state.topics.find((x) => x.topic_id === msg.topic_id);
      if (t) {
        t.last_text = msg.text || (msg.media_type ? `[${msg.media_type}]` : t.last_text);
        t.last_date = msg.date;
        if (!msg.out && state.activeTopicId !== msg.topic_id) {
          t.unread_count = (t.unread_count || 0) + 1;
        }
        renderTopics();
      }
      if (state.activeTopicId !== null && msg.topic_id !== state.activeTopicId) {
        if (!(state.activeTopicId === 1 && !msg.topic_id)) return;
      }
    }

    const sc = $("messages-scroll");
    const nearBottom = sc.scrollHeight - sc.scrollTop - sc.clientHeight < 160;
    const idx = state.messages.findIndex((x) => x.msg_id === msg.msg_id);
    if (idx >= 0) {
      state.messages[idx] = msg;
      if (!patchMessageNode(msg)) renderMessages(false);
      if (shouldScroll && nearBottom) sc.scrollTop = sc.scrollHeight;
      return;
    }

    const last = state.messages[state.messages.length - 1];
    state.messages.push(msg);
    if (!last || msg.date > last.date || (msg.date === last.date && msg.msg_id >= last.msg_id)) {
      const list = $("messages-list");
      const day = fmtDateDay(msg.date);
      const prevDay = last ? fmtDateDay(last.date) : "";
      if (day && day !== prevDay) {
        const sep = document.createElement("div");
        sep.className = "date-sep";
        sep.textContent = day;
        list.appendChild(sep);
      }
      list.appendChild(buildMessageEl(msg));
      if (shouldScroll && nearBottom) sc.scrollTop = sc.scrollHeight;
    } else {
      state.messages.sort((a, b) => a.date - b.date || a.msg_id - b.msg_id);
      renderMessages(shouldScroll && nearBottom);
    }
  }

  function connectSSE() {
    if (state.sse) state.sse.close();
    const sse = new EventSource("/api/events");
    state.sse = sse;

    sse.addEventListener("message_new", (ev) => {
      const msg = JSON.parse(ev.data);
      upsertLiveMessage(msg, true, false);
    });

    sse.addEventListener("media_ready", (ev) => {
      const msg = JSON.parse(ev.data);
      upsertLiveMessage(msg, true, true);
    });

    sse.addEventListener("message_edited", (ev) => {
      const d = JSON.parse(ev.data);
      if (d.peer_id === state.activePeerId) {
        const m = state.messages.find((x) => x.msg_id === d.msg_id);
        if (m) {
          m.text = d.new_text;
          m.edit_count = d.edit_count;
          m.edited_at = d.edited_at;
          m.edits = d.edits || [];
          if (!patchMessageNode(m)) renderMessages(false);
        }
      }
    });

    sse.addEventListener("message_deleted", (ev) => {
      const d = JSON.parse(ev.data);
      if (d.peer_id === state.activePeerId) {
        const m = state.messages.find((x) => x.msg_id === d.msg_id);
        if (m) {
          m.is_deleted = true;
          m.deleted_at = d.deleted_at;
          if (!patchMessageNode(m)) renderMessages(false);
        }
      }
    });

    sse.addEventListener("typing", (ev) => {
      const d = JSON.parse(ev.data);
      clearTimeout(state.typingTimers[d.peer_id]);
      if (d.is_typing) {
        state.typingTimers[d.peer_id] = setTimeout(() => {
          delete state.typingTimers[d.peer_id];
          if (d.peer_id === state.activePeerId) updateChatSubtitle();
        }, 4500);
      } else {
        delete state.typingTimers[d.peer_id];
      }
      if (d.peer_id === state.activePeerId) updateChatSubtitle();
    });

    sse.addEventListener("reminder", (ev) => {
      const d = JSON.parse(ev.data);
      toast(`⏰ Reminder: ${d.text}`);
    });

    sse.addEventListener("chat_read", (ev) => {
      const d = JSON.parse(ev.data);
      const ch = state.chats.find((c) => c.peer_id === d.peer_id);
      if (ch) {
        ch.unread_count = 0;
        if (state.tab === "chats") renderChats();
      }
    });

    sse.addEventListener("media_expired", (ev) => {
      const d = JSON.parse(ev.data);
      if (d.peer_id === state.activePeerId) {
        const m = state.messages.find((x) => x.msg_id === d.msg_id);
        if (m) {
          m.media_url = null;
          m.media_expires_at = null;
          if (!patchMessageNode(m)) renderMessages(false);
        }
      }
    });
  }

  function openLightbox(src) {
    $("lightbox-img").src = src;
    $("lightbox").classList.remove("hidden");
  }

  // Tools modal
  let currentTool = "extract";
  function detectBrowserDevice() {
    const ua = navigator.userAgent || "";
    const isTouch = "ontouchstart" in window || (navigator.maxTouchPoints || 0) > 0;
    const narrow = window.innerWidth <= 760;
    const isAndroid = /Android/i.test(ua);
    const isIOS = /iPhone|iPad|iPod/i.test(ua);
    const isMobile = narrow || (isTouch && (isAndroid || isIOS || /Mobile/i.test(ua)));
    let label = "Desktop";
    if (isAndroid) label = isMobile ? "Android Mobile" : "Android Tablet";
    else if (isIOS) label = /iPad/i.test(ua) ? "iPad Touch" : "iPhone Touch";
    else if (isMobile) label = "Mobile Touch";
    else if (isTouch) label = "Touch Desktop";
    return { isTouch, isMobile, narrow, label };
  }

  function fileIcon(item) {
    if (item.is_dir) return "📁";
    switch (item.kind) {
      case "image": return "🖼";
      case "video": return "🎬";
      case "audio": return "🎵";
      case "pdf": return "📕";
      case "archive": return "🗜";
      case "text": return "📝";
      default: return "📄";
    }
  }

  async function renderTool(name) {
    currentTool = name;
    document.querySelectorAll(".tool-tab").forEach((b) => b.classList.toggle("active", b.dataset.tool === name));
    const dialog = $("tools-modal").querySelector(".modal-dialog");
    if (dialog) dialog.classList.toggle("wide", name === "files");
    const body = $("tool-body");
    body.innerHTML = "";

    if (name === "extract") {
      body.innerHTML = `
        <p class="muted">Extract media, multi-item albums, or text from any <code>t.me/...</code> group/channel link your account can access.</p>
        <input id="extract-url" type="text" placeholder="https://t.me/channel/123" />
        <button id="btn-do-extract" class="primary-btn">Extract & Send</button>
        <div id="extract-res" class="muted"></div>
      `;
      $("btn-do-extract").onclick = async () => {
        const url = $("extract-url").value.trim();
        if (!url) return;
        $("extract-res").textContent = "Extracting...";
        try {
          const res = await api("/api/extract", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ url }),
          });
          $("extract-res").innerHTML = (res.results || []).map((r) => `${r.ok ? "✅" : "❌"} ${esc(r.status)}`).join("<br>");
        } catch (err) {
          $("extract-res").textContent = `❌ ${err.message}`;
        }
      };
    } else if (name === "reminders") {
      const data = await api("/api/reminders");
      body.innerHTML = `
        <div style="display:flex;gap:8px;">
          <input id="rem-spec" type="text" placeholder="e.g. 30m check oven or 18:30 call mom" />
          <button id="btn-add-rem" class="primary-btn">Add</button>
        </div>
        <div id="rem-list"></div>
      `;
      const rlist = $("rem-list");
      for (const r of data.reminders || []) {
        const card = document.createElement("div");
        card.className = "row-card";
        card.innerHTML = `<span>#${r.id} · <b>${fmtDateDay(r.fire_at)} ${fmtClock(r.fire_at)}</b> — ${esc(r.text)}</span>`;
        const del = document.createElement("button");
        del.className = "pill-btn";
        del.textContent = "Delete";
        del.onclick = async () => {
          await api(`/api/reminders/${r.id}`, { method: "DELETE" });
          renderTool("reminders");
        };
        card.appendChild(del);
        rlist.appendChild(card);
      }
      $("btn-add-rem").onclick = async () => {
        try {
          await api("/api/reminders", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ spec: $("rem-spec").value }),
          });
          renderTool("reminders");
        } catch (err) {
          toast(err.message);
        }
      };
    } else if (name === "notes") {
      const data = await api("/api/notes");
      body.innerHTML = `
        <input id="note-key" type="text" placeholder="Note key (e.g. wifi)" />
        <textarea id="note-val" rows="3" placeholder="Note content..."></textarea>
        <button id="btn-save-note" class="primary-btn">Save Note</button>
        <div id="notes-list"></div>
      `;
      const nlist = $("notes-list");
      for (const n of data.notes || []) {
        const card = document.createElement("div");
        card.className = "row-card";
        card.innerHTML = `<div><b>${esc(n.key)}</b><div class="muted">${esc(n.content)}</div></div>`;
        const del = document.createElement("button");
        del.className = "pill-btn";
        del.textContent = "Delete";
        del.onclick = async () => {
          await api(`/api/notes/${encodeURIComponent(n.key)}`, { method: "DELETE" });
          renderTool("notes");
        };
        card.appendChild(del);
        nlist.appendChild(card);
      }
      $("btn-save-note").onclick = async () => {
        try {
          await api("/api/notes", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ key: $("note-key").value, content: $("note-val").value }),
          });
          renderTool("notes");
        } catch (err) {
          toast(err.message);
        }
      };
    } else if (name === "settings") {
      const data = await api("/api/settings");
      const s = data.settings || {};
      const sc = data.self_config || {};
      const allTypes = ["photo", "video", "video_note", "voice", "audio", "gif", "sticker", "document"];
      const webSet = new Set(s.web_media_types || []);
      const banner = document.createElement("div");
      banner.className = "row-card";
      banner.innerHTML = `<div><b>🌐 Web UI Config (Independent)</b><div class="muted">Applies only to the browser interface. Bot archiving & forwarding use your Telegram <code>/menu</code> Self Config.</div></div>`;
      body.appendChild(banner);

      const toggles = [
        ["auto_download_media", "Auto-download media when opening chats in browser"],
        ["auto_sync_on_open", "Auto-sync recent messages when opening a chat"],
        ["show_deleted_badges", "Show deleted badges in Web UI"],
        ["show_edit_badges", "Show edit history badges in Web UI"],
        ["live_toasts", "Show live browser popup notifications"],
        ["notify_on_delete", "Highlight deleted message events in Web UI"],
        ["notify_on_edit", "Highlight edited message events in Web UI"],
        ["notify_on_view_once", "Highlight view-once events in Web UI"],
      ];
      for (const [k, label] of toggles) {
        const row = document.createElement("label");
        row.className = "row-card";
        row.style.cursor = "pointer";
        row.innerHTML = `<span>${label}</span><input type="checkbox" data-setting="${k}" ${s[k] ? "checked" : ""} />`;
        body.appendChild(row);
      }
      const typeChips = allTypes.map((t) => `
        <label class="pill-btn" style="display:inline-flex;align-items:center;gap:5px;cursor:pointer;">
          <input type="checkbox" data-web-type="1" value="${t}" ${webSet.has(t) ? "checked" : ""} />
          <span>${t}</span>
        </label>
      `).join("");
      const extra = document.createElement("div");
      extra.innerHTML = `
        <div class="muted" style="margin:6px 0;">Media types to auto-load in Web browser</div>
        <div class="fm-chip-row" style="margin-bottom:8px;">${typeChips}</div>
        <div class="muted" style="margin:6px 0 4px;">Default chat list filter</div>
        <select id="set-web-filter" class="fm-select" style="width:100%;padding:8px 12px;">
          <option value="all" ${s.default_chat_filter === "all" ? "selected" : ""}>All chats</option>
          <option value="user" ${s.default_chat_filter === "user" ? "selected" : ""}>DMs only</option>
          <option value="group" ${s.default_chat_filter === "group" ? "selected" : ""}>Groups only</option>
          <option value="channel" ${s.default_chat_filter === "channel" ? "selected" : ""}>Channels only</option>
        </select>
        <div class="muted" style="margin:8px 0 4px;">Max auto-load media MB in browser (0 = unlimited)</div>
        <input id="set-maxmb" type="number" value="${Number(s.max_web_media_mb ?? 50)}" />
        <div class="muted" style="margin:8px 0 4px;">Group temp media cache TTL (hours)</div>
        <input id="set-temphrs" type="number" value="${Number(s.temp_media_ttl_hours ?? 24)}" />
        <button id="btn-save-settings" class="primary-btn" style="margin-top:10px;">Save Web Config</button>

        <div class="dev-card" style="margin-top:12px;">
          <div class="dev-card-title"><span>🤖 Telegram Self Config (Read-Only)</span><span>Own Chat /menu</span></div>
          <div class="muted">Change these inside your Telegram Saved Messages using <code>/menu</code>, <code>/save</code>, or <code>/fwd</code>.</div>
          <div class="dev-kv"><span class="dev-k">Save Media</span><span class="dev-v">${sc.save_media ? "ON" : "OFF"} (${esc((sc.save_media_types || []).join(", ") || "none")})</span></div>
          <div class="dev-kv"><span class="dev-k">Forward Target</span><span class="dev-v">${esc(sc.forward_to || "OFF")}</span></div>
          <div class="dev-kv"><span class="dev-k">Forward Types</span><span class="dev-v">${esc((sc.forward_media_types || []).join(", ") || "none")}</span></div>
          <div class="dev-kv"><span class="dev-k">Link Auto-Extract</span><span class="dev-v">Own Chat Only</span></div>
        </div>
      `;
      body.appendChild(extra);
      $("btn-save-settings").onclick = async () => {
        const webTypes = [...body.querySelectorAll('input[data-web-type="1"]:checked')].map((x) => x.value);
        const payload = {
          default_chat_filter: $("set-web-filter").value,
          max_web_media_mb: Number($("set-maxmb").value),
          temp_media_ttl_hours: Number($("set-temphrs").value),
          web_media_types: webTypes,
        };
        body.querySelectorAll("input[data-setting]").forEach((cb) => {
          payload[cb.dataset.setting] = cb.checked;
        });
        await api("/api/settings", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        });
        toast("Web config saved (Self config unchanged)");
      };
    } else if (name === "device") {
      body.innerHTML = `<div class="muted">Loading device information...</div>`;
      let info;
      try {
        info = await api("/api/device");
      } catch (err) {
        body.innerHTML = `<div class="muted">❌ Failed to load device info: ${esc(err.message)}</div>`;
        return;
      }

      const kv = (k, v) =>
        `<div class="dev-kv"><span class="dev-k">${esc(k)}</span><span class="dev-v">${esc(v ?? "N/A")}</span></div>`;
      const bar = (pct, tone = "") => {
        const clamped = Math.max(0, Math.min(100, Number(pct) || 0));
        return `<div class="dev-bar"><div class="dev-bar-fill ${tone}" style="width:${clamped}%"></div></div>`;
      };
      const usageTone = (pct) => (pct >= 90 ? "crit" : pct >= 75 ? "warn" : "good");
      const batTone = (pct) => (pct <= 15 ? "crit" : pct <= 35 ? "warn" : "good");

      const d = info.device || {};
      const hw = info.hardware || {};
      const st = info.storage || {};
      const bat = info.battery || {};
      const net = info.network || {};

      const ramPct = hw.ram_percent;
      const ramBarHtml =
        ramPct != null
          ? `${bar(ramPct, usageTone(ramPct))}${kv("RAM Usage", `${hw.ram_used_human} / ${hw.ram_total_human} (${ramPct}%)`)}${kv("RAM Available", hw.ram_available_human)}`
          : kv("RAM", hw.ram_total_human || "Unknown");

      const swapHtml =
        hw.swap_total_bytes > 0
          ? kv("Swap", `${hw.swap_used_human} / ${hw.swap_total_human}`)
          : "";

      const diskPct = st.percent ?? 0;
      const netSummary = net.connection_detail
        ? `${net.connection_type} (${net.connection_detail})`
        : (net.connection_type || (net.telegram_online ? "Online" : "Offline"));
      const tempVal = bat.temperature_c != null ? bat.temperature_c : hw.temperature_c;
      const thermalZones = (bat.thermal_zones && bat.thermal_zones.length ? bat.thermal_zones : hw.thermal_zones) || [];
      const thermalZonesSummary = thermalZones.slice(0, 3).map((z) => `${z.name}: ${z.temp_c}°C`).join(" · ");

      const batBadge = bat.present
        ? (bat.percent != null
            ? `${bat.is_charging ? "⚡ " : ""}${bat.percent}% · ${bat.charging_state || bat.status || "Battery"}`
            : (bat.charging_state || bat.status || "Battery"))
        : (bat.plugged && bat.plugged !== "Unknown" ? bat.plugged : (bat.charging_state || "Other Info"));
      const batExtraParts = [];
      if (bat.power_w != null) batExtraParts.push(`${bat.power_w} W`);
      if (bat.voltage_v != null) batExtraParts.push(`${bat.voltage_v} V`);
      if (bat.current_ma != null) batExtraParts.push(`${bat.current_ma} mA`);
      const batHtml = bat.present
        ? `${bat.percent != null ? bar(bat.percent, batTone(bat.percent)) : ""}
           ${kv("Battery %", bat.percent != null ? `${bat.percent}%` : "Unknown")}
           ${kv("Charging", bat.is_charging ? "⚡ Yes (Charging)" : (bat.plugged_in ? `🔌 No (${bat.charging_state || "Plugged in"})` : "🔋 No (Discharging)"))}
           ${kv("Power Source", bat.plugged || bat.power_source || "Unknown")}
           ${tempVal != null ? kv("Temperature", `${tempVal} °C`) : ""}
           ${bat.health ? kv("Health", bat.health) : ""}
           ${bat.technology ? kv("Technology", bat.technology) : ""}
           ${batExtraParts.length ? kv("Electrical", batExtraParts.join(" · ")) : ""}
           ${bat.cycle_count != null ? kv("Cycle Count", bat.cycle_count) : ""}`
        : `<div id="host-browser-battery-fallback"></div>
           ${kv("Battery Status", bat.status || "Unavailable")}
           ${bat.power_source || bat.plugged ? kv("Power Source", bat.power_source || bat.plugged) : ""}
           ${tempVal != null ? kv("Device Temp", `${tempVal} °C`) : ""}
           ${thermalZonesSummary ? kv("Thermal Sensors", thermalZonesSummary) : ""}
           ${kv("Device", `${(d.kind || "host").toUpperCase()} · ${d.os || "Unknown"}`)}
           ${kv("CPU & RAM", `${hw.cpu_cores || "?"} cores${hw.ram_percent != null ? ` · ${hw.ram_percent}% RAM (${hw.ram_used_human}/${hw.ram_total_human})` : ""}`)}
           ${kv("Storage Free", `${st.free_human || "Unknown"} (${diskPct}% used)`)}
           ${kv("Connection", netSummary)}
           ${kv("Uptime", d.uptime_human && d.uptime_human !== "Unknown" ? `${d.uptime_human} (Bot ${d.bot_uptime_human})` : `Bot ${d.bot_uptime_human || "Unknown"}`)}
           ${bat.hint ? `<div class="muted" style="margin-top:6px;">${esc(bat.hint)}</div>` : ""}`;

      const ifacesHtml = (net.interfaces || [])
        .map(
          (iface) => `
          <div class="dev-iface">
            <div class="dev-iface-top">
              <span>${esc(iface.name)}${iface.type ? ` · ${esc(iface.type)}` : ""}${iface.mac ? ` · ${esc(iface.mac)}` : ""}</span>
              <span class="dev-pill ${iface.state === "up" ? "up" : ""}">${esc(iface.state)}</span>
            </div>
            ${
              iface.rx_human || iface.tx_human
                ? `<div class="muted">RX: ${esc(iface.rx_human || "0 B")} · TX: ${esc(iface.tx_human || "0 B")}${iface.mtu ? ` · MTU ${esc(iface.mtu)}` : ""}</div>`
                : ""
            }
          </div>`
        )
        .join("");

      const conn = navigator.connection || navigator.mozConnection || navigator.webkitConnection;
      const connTypeMap = { wifi: "Wi-Fi", ethernet: "Ethernet", cellular: "Cellular", bluetooth: "Bluetooth", wimax: "WiMAX", none: "Offline" };
      const browserNetParts = [];
      if (conn?.type && connTypeMap[conn.type]) browserNetParts.push(connTypeMap[conn.type]);
      if (conn?.effectiveType) browserNetParts.push(conn.effectiveType.toUpperCase());
      if (conn?.downlink) browserNetParts.push(`${conn.downlink} Mbps`);
      const browserNet = conn
        ? (browserNetParts.join(" · ") || "Online")
        : navigator.onLine
          ? "Online"
          : "Offline";

      body.innerHTML = `
        <div class="dev-head">
          <span class="muted">Updated ${esc(fmtClock(info.collected_at || Date.now() / 1000))}</span>
          <button id="btn-refresh-device" class="pill-btn">↻ Refresh</button>
        </div>
        <div class="dev-grid">
          <div class="dev-card">
            <div class="dev-card-title"><span>🖥 Device & System</span><span>${esc((d.kind || "").toUpperCase())}</span></div>
            ${kv("Hostname", d.hostname)}
            ${kv("OS", d.os)}
            ${kv("Architecture", d.arch)}
            ${kv("Python", d.python)}
            ${kv("System Uptime", d.uptime_human)}
            ${kv("Bot Uptime", d.bot_uptime_human)}
            ${kv("Local Time", d.local_time)}
          </div>

          <div class="dev-card">
            <div class="dev-card-title"><span>⚙ Hardware</span><span>${esc(hw.cpu_cores)} cores</span></div>
            ${kv("CPU", hw.cpu_model)}
            ${hw.load_avg ? kv("Load Avg (1/5/15m)", hw.load_avg.join(" · ")) : ""}
            ${hw.temperature_c != null ? kv("Temperature", `${hw.temperature_c} °C`) : ""}
            ${ramBarHtml}
            ${swapHtml}
          </div>

          <div class="dev-card">
            <div class="dev-card-title"><span>💾 Storage</span><span>${esc(diskPct)}% used</span></div>
            ${bar(diskPct, usageTone(diskPct))}
            ${kv("Disk Used", `${st.used_human} / ${st.total_human}`)}
            ${kv("Disk Free", st.free_human)}
            ${kv("Archive DB", st.db_size_human)}
            ${kv("Media Folder", st.media_size_human)}
            ${kv("Base Path", st.path)}
          </div>

          <div class="dev-card">
            <div class="dev-card-title"><span>${bat.present ? "🔋 Battery" : "🔋 Power & Other Info"}</span><span id="dev-battery-badge">${esc(batBadge)}</span></div>
            ${batHtml}
          </div>

          <div class="dev-card">
            <div class="dev-card-title"><span>🌐 Network</span><span>${esc(net.connection_type || (net.telegram_online ? "Online" : "Offline"))}</span></div>
            ${kv("Connection Type", net.connection_detail ? `${net.connection_type} (${net.connection_detail})` : (net.connection_type || "Unknown"))}
            ${kv("Telegram", net.telegram_online ? "Online" : "Offline")}
            ${kv("Primary IP", net.primary_ip || "Unavailable")}
            ${net.ips?.length ? kv("IP Addresses", net.ips.join(", ")) : ""}
            ${kv("Web Server", `${net.web_host}:${net.web_port}`)}
            ${kv("Cloudflare Tunnel", net.tunnel_url || "Inactive / Disabled")}
            ${ifacesHtml || `<div class="muted">No interface details available</div>`}
          </div>

          <div class="dev-card">
            <div class="dev-card-title"><span>📱 This Browser (Client)</span><span>${navigator.onLine ? "Online" : "Offline"}</span></div>
            ${kv("Platform", navigator.platform || "Unknown")}
            ${kv("Screen", `${window.screen.width}×${window.screen.height}`)}
            ${navigator.hardwareConcurrency ? kv("Browser CPU Threads", navigator.hardwareConcurrency) : ""}
            ${navigator.deviceMemory ? kv("Device Memory", `~${navigator.deviceMemory} GB`) : ""}
            ${kv("Connection", browserNet)}
            <div id="client-battery-slot"></div>
          </div>
        </div>
      `;

      $("btn-refresh-device").onclick = () => renderTool("device");

      if (typeof navigator.getBattery === "function") {
        navigator.getBattery().then((b) => {
          const pct = Math.round((b.level ?? 0) * 100);
          const slot = $("client-battery-slot");
          if (slot) {
            slot.innerHTML = kv("Client Battery", `${b.charging ? "⚡ " : "🔋 "}${pct}% (${b.charging ? "Charging" : "Not charging"})`);
          }
          if (!bat.present) {
            const hostSlot = $("host-browser-battery-fallback");
            if (hostSlot) {
              hostSlot.innerHTML = `${bar(pct, batTone(pct))}${kv("Browser Battery %", `${pct}%`)}${kv("Charging", b.charging ? "⚡ Yes (Charging)" : "🔋 No (Not charging)")}`;
            }
            const badge = $("dev-battery-badge");
            if (badge) {
              badge.textContent = `${b.charging ? "⚡ " : ""}${pct}% · Browser`;
            }
          }
        }).catch(() => {});
      }
    } else if (name === "files") {
      await renderFileManager(body);
    }
  }

  async function renderFileManager(body) {
    const fm = state.fm;
    const clientDev = detectBrowserDevice();
    body.innerHTML = `<div class="muted">Loading device file manager...</div>`;
    let setup;
    try {
      setup = await api("/api/files/setup");
      fm.setup = setup;
    } catch (err) {
      body.innerHTML = `<div class="muted">❌ Failed to load file manager setup: ${esc(err.message)}</div>`;
      return;
    }

    const cfg = setup.config || {};
    if (!fm.cwd) {
      fm.cwd = cfg.default_path || setup.recommended_default_path || setup.bot_dir || "";
    }
    if (fm.showHidden === null) fm.showHidden = !!cfg.show_hidden;

    const effectiveView = () => {
      if (fm.viewMode) return fm.viewMode;
      if (cfg.view_mode === "list" || cfg.view_mode === "grid") return cfg.view_mode;
      return clientDev.isMobile ? "list" : "grid";
    };

    const devLabelMap = {
      termux: "Android / Termux",
      windows: "Windows",
      macos: "macOS",
      linux: "Linux",
    };
    const scopeLabelMap = {
      device: "Full Device & Drives",
      home: "Home & Bot",
      bot: "Bot & Media Only",
    };

    let listing = null;
    let listError = null;
    if (cfg.enabled && !fm.setupOpen) {
      try {
        const qs = new URLSearchParams({
          path: fm.cwd,
          hidden: fm.showHidden ? "1" : "0",
          sort: fm.sortBy,
          dir: fm.sortDir,
          q: fm.query,
        });
        listing = await api(`/api/files/list?${qs.toString()}`);
        fm.listing = listing;
        fm.cwd = listing.path;
        // Drop stale selections
        const validSet = new Set((listing.items || []).map((x) => x.path));
        fm.selected = new Set([...fm.selected].filter((p) => validSet.has(p)));
      } catch (err) {
        listError = err.message;
      }
    }

    const termuxNeedsSetup =
      setup.device_kind === "termux" && !setup.termux_storage_ready;

    const firstTimePrompt = !cfg.configured && !fm.setupOpen;

    const renderSetupPanelHtml = () => {
      const quickDefaults = [
        ...(setup.places || []).filter((p) => p.exists && p.readable),
        ...(setup.drives || []).filter((d) => d.exists && d.readable),
      ].slice(0, 8);
      return `
        <div class="fm-setup-box">
          <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;">
            <div>
              <b>⚙ Device File Manager Setup</b>
              <div class="muted">Tailored for <b>${esc(devLabelMap[setup.device_kind] || setup.device_kind)}</b> (${esc(setup.hostname)}) · Browser: <b>${esc(clientDev.label)}</b></div>
            </div>
            ${cfg.enabled ? `<button id="fm-btn-close-setup" class="pill-btn">Back to Files</button>` : ""}
          </div>

          <div>
            <div class="muted" style="margin-bottom:6px;">1. Access Scope (Host Device Security Boundary)</div>
            <div class="fm-scope-grid">
              <button type="button" class="fm-scope-opt ${cfg.scope === "device" ? "active" : ""}" data-scope="device">
                <b>🌐 Full Device & Drives</b>
                <span class="muted">${setup.device_kind === "windows" ? "Browse C:\\, D:\\, User & Bot folders" : setup.device_kind === "termux" ? "Browse /sdcard, SD card, Termux & Bot" : "Browse /, mounted drives, Home & Bot"}</span>
              </button>
              <button type="button" class="fm-scope-opt ${cfg.scope === "home" ? "active" : ""}" data-scope="home">
                <b>🏠 User Home & Bot</b>
                <span class="muted">Restrict browsing to your Home directory & Bot workspace</span>
              </button>
              <button type="button" class="fm-scope-opt ${cfg.scope === "bot" ? "active" : ""}" data-scope="bot">
                <b>🤖 Bot & Media Only</b>
                <span class="muted">Sandbox strictly inside archive folder & media/</span>
              </button>
            </div>
          </div>

          <div>
            <div class="muted" style="margin-bottom:6px;">2. Default Start Folder (for ${esc(devLabelMap[setup.device_kind] || setup.device_kind)})</div>
            <div class="fm-chip-row" style="margin-bottom:6px;">
              ${quickDefaults.map((p) => `<button type="button" class="pill-btn fm-def-chip" data-path="${esc(p.path)}">${esc(p.icon)} ${esc(p.label)}</button>`).join("")}
            </div>
            <input id="fm-setup-default-path" type="text" value="${esc(cfg.default_path || setup.recommended_default_path || "")}" placeholder="Start directory path..." />
          </div>

          <div>
            <div class="muted" style="margin-bottom:6px;">3. Browser Layout Mode (Detected: ${esc(clientDev.label)})</div>
            <select id="fm-setup-view" class="fm-select" style="width:100%;padding:8px 12px;">
              <option value="auto" ${cfg.view_mode === "auto" ? "selected" : ""}>Auto — Adapt to browser device (${clientDev.isMobile ? "Touch List on Mobile" : "Grid on Desktop"})</option>
              <option value="list" ${cfg.view_mode === "list" ? "selected" : ""}>Always List View</option>
              <option value="grid" ${cfg.view_mode === "grid" ? "selected" : ""}>Always Grid View</option>
            </select>
          </div>

          <label class="row-card" style="cursor:pointer;">
            <span>Enable Browser File Manager</span>
            <input id="fm-setup-enabled" type="checkbox" ${cfg.enabled ? "checked" : ""} />
          </label>
          <label class="row-card" style="cursor:pointer;">
            <span>Allow uploads, new folders, renames & text edits</span>
            <input id="fm-setup-write" type="checkbox" ${cfg.allow_write ? "checked" : ""} />
          </label>
          <label class="row-card" style="cursor:pointer;">
            <span>Allow deleting files and folders</span>
            <input id="fm-setup-delete" type="checkbox" ${cfg.allow_delete ? "checked" : ""} />
          </label>
          <label class="row-card" style="cursor:pointer;">
            <span>Show hidden dotfiles by default</span>
            <input id="fm-setup-hidden" type="checkbox" ${cfg.show_hidden ? "checked" : ""} />
          </label>

          ${setup.device_kind === "termux" ? `
            <div class="fm-banner-warn">
              <div>
                <b>📱 Android / Termux Storage:</b>
                ${setup.termux_storage_ready ? "Shared storage (/sdcard) is accessible." : "Shared storage is not linked yet. Grant Android storage permission to browse Downloads/DCIM."}
              </div>
              ${setup.termux_has_setup_cmd ? `<button id="fm-btn-termux-perm" type="button" class="pill-btn">Grant Storage Access</button>` : ""}
            </div>
          ` : ""}

          <div style="display:flex;gap:8px;align-items:center;">
            <button id="fm-btn-save-setup" class="primary-btn">Save Device Setup</button>
            <span class="muted">Persists to <code>config.json</code></span>
          </div>
        </div>
      `;
    };

    const placesHtml = () => {
      const placeBtns = (setup.places || []).map((p) => {
        const active = listing && listing.path === p.path ? "active" : "";
        const dis = !p.readable ? "disabled" : "";
        return `<button class="fm-place-btn ${active} ${dis}" data-nav="${esc(p.path)}" title="${esc(p.path)}">
          <span>${esc(p.icon)}</span>
          <span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${esc(p.label)}</span>
          ${!p.exists ? `<span class="fm-place-meta">missing</span>` : ""}
        </button>`;
      }).join("");
      const driveBtns = (setup.drives || []).map((d) => {
        const active = listing && listing.path === d.path ? "active" : "";
        const free = d.disk?.free_human ? d.disk.free_human : "";
        return `<button class="fm-place-btn ${active}" data-nav="${esc(d.path)}" title="${esc(d.path)}">
          <span>${esc(d.icon)}</span>
          <span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${esc(d.label)}</span>
          ${free ? `<span class="fm-place-meta">${esc(free)}</span>` : ""}
        </button>`;
      }).join("");
      return `
        <div class="fm-places">
          <div class="fm-sec-title">${esc(devLabelMap[setup.device_kind] || "Device")} Places</div>
          ${placeBtns}
          ${driveBtns ? `<div class="fm-sec-title">Drives & Volumes</div>${driveBtns}` : ""}
        </div>
      `;
    };

    const view = effectiveView();
    const itemsHtml = () => {
      if (!cfg.enabled) {
        return `<div class="muted" style="padding:16px;">File manager is currently disabled. Enable it in Setup.</div>`;
      }
      if (listError) {
        return `<div class="muted" style="padding:16px;">❌ ${esc(listError)}</div>`;
      }
      const items = listing?.items || [];
      if (!items.length) {
        return `<div class="muted" style="padding:20px;text-align:center;">This folder is empty.</div>`;
      }
      if (view === "grid") {
        return `<div class="fm-items grid">${items.map((it) => {
          const sel = fm.selected.has(it.path) ? "selected" : "";
          const checked = fm.selected.has(it.path) ? "checked" : "";
          return `
            <div class="fm-card ${sel}" data-path="${esc(it.path)}" data-dir="${it.is_dir ? "1" : "0"}">
              <input type="checkbox" class="fm-card-check fm-sel-cb" data-path="${esc(it.path)}" ${checked} />
              ${!it.is_dir ? `<button class="icon-btn small fm-card-dl fm-act-dl" data-path="${esc(it.path)}" title="Download">⬇</button>` : ""}
              <button class="icon-btn small fm-card-more fm-act-menu" data-path="${esc(it.path)}" title="Actions">⋯</button>
              <div class="fm-ico">${fileIcon(it)}</div>
              <div class="fm-name" title="${esc(it.name)}">${esc(it.name)}</div>
              <div class="fm-sub">${esc(it.size_human)}</div>
            </div>
          `;
        }).join("")}</div>`;
      }
      return `<div class="fm-items list">${items.map((it) => {
        const sel = fm.selected.has(it.path) ? "selected" : "";
        const checked = fm.selected.has(it.path) ? "checked" : "";
        const dtStr = it.mtime ? `${fmtShortTime(it.mtime)} ${fmtClock(it.mtime)}` : "";
        return `
          <div class="fm-row ${sel}" data-path="${esc(it.path)}" data-dir="${it.is_dir ? "1" : "0"}">
            <input type="checkbox" class="fm-sel-cb" data-path="${esc(it.path)}" ${checked} />
            <div class="fm-ico">${fileIcon(it)}</div>
            <div class="fm-name-col">
              <div class="fm-name" title="${esc(it.name)}">${esc(it.name)}${it.is_symlink ? " ↪" : ""}</div>
              <div class="fm-sub">${esc(it.kind)}${dtStr ? ` · ${esc(dtStr)}` : ""}</div>
            </div>
            <div class="fm-size">${esc(it.size_human)}</div>
            <div class="fm-row-actions">
              ${!it.is_dir ? `<button class="icon-btn small fm-act-dl" data-path="${esc(it.path)}" title="Download">⬇</button>` : ""}
              <button class="icon-btn small fm-act-menu" data-path="${esc(it.path)}" title="More actions">⋯</button>
            </div>
          </div>
        `;
      }).join("")}</div>`;
    };

    const crumbsHtml = (listing?.breadcrumbs || [])
      .map((c, idx, arr) => {
        const isLast = idx === arr.length - 1;
        return `<button class="fm-crumb ${isLast ? "current" : ""}" data-nav="${esc(c.path)}">${esc(c.label)}</button>${!isLast ? `<span class="fm-crumb-sep">/</span>` : ""}`;
      })
      .join("");

    const items = listing?.items || [];
    const selCount = fm.selected.size;
    const allSelected = items.length > 0 && items.every((it) => fm.selected.has(it.path));
    const clipInfo = fm.clipboard;

    body.innerHTML = `
      <div class="fm-root">
        <div class="fm-top-bar">
          <div class="fm-badges">
            <span class="fm-badge">🖥 ${esc(devLabelMap[setup.device_kind] || setup.device_kind)}</span>
            <span class="fm-badge client">📱 ${esc(clientDev.label)}</span>
            <span class="fm-badge">🔒 ${esc(scopeLabelMap[cfg.scope] || cfg.scope)}</span>
            ${termuxNeedsSetup ? `<span class="fm-badge warn">⚠ Storage Setup Needed</span>` : ""}
          </div>
          <div class="fm-top-actions">
            <button id="fm-btn-view" class="pill-btn" title="Switch List / Grid view">${view === "grid" ? "☰ List" : "⊞ Grid"}</button>
            <button id="fm-btn-setup" class="pill-btn ${fm.setupOpen ? "active" : ""}">⚙ Setup</button>
            <button id="fm-btn-refresh" class="pill-btn">↻</button>
          </div>
        </div>

        ${firstTimePrompt ? `
          <div class="fm-banner-warn">
            <span>Detected <b>${esc(devLabelMap[setup.device_kind] || setup.device_kind)}</b> host & <b>${esc(clientDev.label)}</b> browser. Configure default folder & scope?</span>
            <button id="fm-btn-quick-setup" class="pill-btn">Configure Setup</button>
          </div>
        ` : ""}

        ${termuxNeedsSetup && !fm.setupOpen ? `
          <div class="fm-banner-warn">
            <span>📱 Android shared storage (<code>/sdcard</code>) is not accessible yet.</span>
            ${setup.termux_has_setup_cmd ? `<button id="fm-btn-termux-quick" class="pill-btn">Run Storage Setup</button>` : `<span class="muted">Run <code>termux-setup-storage</code> in Termux.</span>`}
          </div>
        ` : ""}

        ${fm.setupOpen || !cfg.enabled ? renderSetupPanelHtml() : `
          <div class="fm-shell">
            ${placesHtml()}
            <div class="fm-main">
              <div class="fm-nav-row">
                <button id="fm-btn-up" class="pill-btn" ${listing?.parent ? "" : "disabled"} title="Parent folder">↑ Up</button>
                <div class="fm-breadcrumbs">${crumbsHtml || `<span class="muted">${esc(fm.cwd)}</span>`}</div>
              </div>

              <div class="fm-toolbar">
                <input id="fm-filter" class="fm-filter-input" type="search" value="${esc(fm.query)}" placeholder="Filter current folder..." />
                <select id="fm-sort" class="fm-select">
                  <option value="name" ${fm.sortBy === "name" ? "selected" : ""}>Name</option>
                  <option value="size" ${fm.sortBy === "size" ? "selected" : ""}>Size</option>
                  <option value="mtime" ${fm.sortBy === "mtime" ? "selected" : ""}>Modified</option>
                  <option value="type" ${fm.sortBy === "type" ? "selected" : ""}>Type</option>
                </select>
                <button id="fm-btn-hidden" class="pill-btn ${fm.showHidden ? "active" : ""}" title="Toggle hidden files">👁</button>
                ${items.length > 0 ? `<button id="fm-btn-select-all" class="pill-btn ${allSelected ? "active" : ""}" title="Select or deselect all items in this folder">${allSelected ? "☑ Deselect All" : "☑ Select All"}</button>` : ""}
                ${listing?.can_write ? `<button id="fm-btn-mkdir" class="pill-btn">+ Folder</button>` : ""}
                ${listing?.can_write ? `<button id="fm-btn-upload" class="pill-btn">⬆ Upload</button><input id="fm-upload-input" type="file" multiple hidden />` : ""}
                ${clipInfo && listing?.can_write ? `<button id="fm-btn-paste" class="pill-btn active">📋 Paste (${clipInfo.paths.length})</button>` : ""}
              </div>

              <div id="fm-dropzone" class="fm-dropzone">
                ${itemsHtml()}
              </div>

              <div class="fm-footer">
                <div>
                  ${listing ? `${listing.total_dirs} folders · ${listing.total_files} files (${esc(listing.total_size_human)})` : ""}
                  ${listing?.disk ? ` · Disk free: <b>${esc(listing.disk.free_human)}</b>` : ""}
                </div>
                <div class="fm-sel-bar">
                  ${selCount > 0 ? `
                    <span><b>${selCount}</b> selected</span>
                    <button id="fm-btn-dl-sel" class="pill-btn">⬇ Download</button>
                    <button id="fm-btn-zip" class="pill-btn">📦 Zip</button>
                    ${listing?.can_write ? `<button id="fm-btn-copy-sel" class="pill-btn">Copy</button><button id="fm-btn-move-sel" class="pill-btn">Move</button>` : ""}
                    ${listing?.can_delete ? `<button id="fm-btn-del-sel" class="pill-btn">🗑 Delete</button>` : ""}
                    <button id="fm-btn-clear-sel" class="pill-btn">Clear</button>
                  ` : `<span class="muted">${clientDev.isTouch ? "Tap item to open · ⋯ for actions" : "Click to open · Drag files here to upload"}</span>`}
                </div>
              </div>
            </div>
          </div>
        `}
      </div>
    `;

    // Bind top bar events
    $("fm-btn-refresh").onclick = () => renderFileManager(body);
    $("fm-btn-view").onclick = () => {
      fm.viewMode = view === "grid" ? "list" : "grid";
      renderFileManager(body);
    };
    $("fm-btn-setup").onclick = () => {
      fm.setupOpen = !fm.setupOpen;
      renderFileManager(body);
    };
    const quickSetupBtn = $("fm-btn-quick-setup");
    if (quickSetupBtn) {
      quickSetupBtn.onclick = () => {
        fm.setupOpen = true;
        renderFileManager(body);
      };
    }
    const termuxQuickBtn = $("fm-btn-termux-quick");
    if (termuxQuickBtn) {
      termuxQuickBtn.onclick = async () => {
        try {
          await api("/api/files/termux-storage-setup", { method: "POST" });
          toast("Termux storage setup triggered");
          renderFileManager(body);
        } catch (err) {
          toast(err.message);
        }
      };
    }

    // Bind Setup Panel events
    if (fm.setupOpen || !cfg.enabled) {
      let chosenScope = cfg.scope || "device";
      body.querySelectorAll(".fm-scope-opt").forEach((btn) => {
        btn.onclick = () => {
          chosenScope = btn.dataset.scope;
          body.querySelectorAll(".fm-scope-opt").forEach((b) => b.classList.toggle("active", b === btn));
        };
      });
      body.querySelectorAll(".fm-def-chip").forEach((chip) => {
        chip.onclick = () => {
          $("fm-setup-default-path").value = chip.dataset.path;
        };
      });
      const closeSetup = $("fm-btn-close-setup");
      if (closeSetup) {
        closeSetup.onclick = () => {
          fm.setupOpen = false;
          renderFileManager(body);
        };
      }
      const termuxPerm = $("fm-btn-termux-perm");
      if (termuxPerm) {
        termuxPerm.onclick = async () => {
          try {
            await api("/api/files/termux-storage-setup", { method: "POST" });
            toast("Storage setup invoked. Check Android permission prompt.");
            renderFileManager(body);
          } catch (err) {
            toast(err.message);
          }
        };
      }
      $("fm-btn-save-setup").onclick = async () => {
        const defPath = $("fm-setup-default-path").value.trim();
        try {
          const res = await api("/api/files/setup", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              enabled: $("fm-setup-enabled").checked,
              scope: chosenScope,
              default_path: defPath,
              view_mode: $("fm-setup-view").value,
              allow_write: $("fm-setup-write").checked,
              allow_delete: $("fm-setup-delete").checked,
              show_hidden: $("fm-setup-hidden").checked,
              configured: true,
            }),
          });
          fm.showHidden = res.config.show_hidden;
          fm.viewMode = null;
          if (res.config.default_path) fm.cwd = res.config.default_path;
          fm.setupOpen = false;
          toast("File Manager setup saved");
          renderFileManager(body);
        } catch (err) {
          toast(`Setup error: ${err.message}`);
        }
      };
      return;
    }

    // Navigation
    const navTo = (targetPath) => {
      fm.cwd = targetPath;
      fm.query = "";
      fm.selected.clear();
      renderFileManager(body);
    };
    body.querySelectorAll("[data-nav]").forEach((el) => {
      el.onclick = () => navTo(el.dataset.nav);
    });
    const upBtn = $("fm-btn-up");
    if (upBtn && listing?.parent) {
      upBtn.onclick = () => navTo(listing.parent);
    }

    // Toolbar
    let filterTimer = null;
    $("fm-filter").oninput = (ev) => {
      fm.query = ev.target.value;
      clearTimeout(filterTimer);
      filterTimer = setTimeout(() => renderFileManager(body), 220);
    };
    $("fm-sort").onchange = (ev) => {
      fm.sortBy = ev.target.value;
      renderFileManager(body);
    };
    $("fm-btn-hidden").onclick = () => {
      fm.showHidden = !fm.showHidden;
      renderFileManager(body);
    };
    const mkdirBtn = $("fm-btn-mkdir");
    if (mkdirBtn) {
      mkdirBtn.onclick = async () => {
        const name = prompt("New folder name:");
        if (!name) return;
        try {
          await api("/api/files/mkdir", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ parent: fm.cwd, name }),
          });
          toast("Folder created");
          renderFileManager(body);
        } catch (err) {
          toast(err.message);
        }
      };
    }

    const uploadFiles = async (fileList) => {
      if (!fileList || !fileList.length) return;
      const fd = new FormData();
      fd.append("dir", fm.cwd);
      for (const f of fileList) fd.append("file", f, f.name);
      try {
        toast(`Uploading ${fileList.length} file(s)...`);
        await api(`/api/files/upload?dir=${encodeURIComponent(fm.cwd)}`, { method: "POST", body: fd });
        toast("Upload complete");
        renderFileManager(body);
      } catch (err) {
        toast(`Upload failed: ${err.message}`);
      }
    };
    const uploadBtn = $("fm-btn-upload");
    if (uploadBtn) {
      uploadBtn.onclick = () => $("fm-upload-input").click();
      $("fm-upload-input").onchange = (ev) => uploadFiles(ev.target.files);
    }

    const dz = $("fm-dropzone");
    if (dz && listing?.can_write) {
      dz.addEventListener("dragover", (ev) => {
        ev.preventDefault();
        dz.classList.add("drag-over");
      });
      dz.addEventListener("dragleave", () => dz.classList.remove("drag-over"));
      dz.addEventListener("drop", (ev) => {
        ev.preventDefault();
        dz.classList.remove("drag-over");
        if (ev.dataTransfer?.files?.length) uploadFiles(ev.dataTransfer.files);
      });
    }

    const pasteBtn = $("fm-btn-paste");
    if (pasteBtn && fm.clipboard) {
      pasteBtn.onclick = async () => {
        try {
          for (const p of fm.clipboard.paths) {
            await api("/api/files/transfer", {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ path: p, dest_dir: fm.cwd, mode: fm.clipboard.mode }),
            });
          }
          toast(`${fm.clipboard.mode === "move" ? "Moved" : "Copied"} ${fm.clipboard.paths.length} item(s)`);
          if (fm.clipboard.mode === "move") fm.clipboard = null;
          renderFileManager(body);
        } catch (err) {
          toast(err.message);
        }
      };
    }

    // Selection checkboxes
    body.querySelectorAll(".fm-sel-cb").forEach((cb) => {
      cb.onclick = (ev) => ev.stopPropagation();
      cb.onchange = () => {
        if (cb.checked) fm.selected.add(cb.dataset.path);
        else fm.selected.delete(cb.dataset.path);
        renderFileManager(body);
      };
    });

    // Item clicks
    const itemsByPath = new Map((listing?.items || []).map((x) => [x.path, x]));
    body.querySelectorAll(".fm-row, .fm-card").forEach((el) => {
      el.onclick = (ev) => {
        if (ev.target.closest("button, input")) return;
        const item = itemsByPath.get(el.dataset.path);
        if (!item) return;
        if (item.is_dir) navTo(item.path);
        else openFilePreview(item, body);
      };
    });

    body.querySelectorAll(".fm-act-dl").forEach((btn) => {
      btn.onclick = (ev) => {
        ev.stopPropagation();
        const item = itemsByPath.get(btn.dataset.path);
        triggerFileDownload(btn.dataset.path, item?.name);
      };
    });

    const selectAllBtn = $("fm-btn-select-all");
    if (selectAllBtn) {
      selectAllBtn.onclick = () => {
        if (allSelected) {
          for (const it of items) fm.selected.delete(it.path);
        } else {
          for (const it of items) fm.selected.add(it.path);
        }
        renderFileManager(body);
      };
    }

    body.querySelectorAll(".fm-act-menu").forEach((btn) => {
      btn.onclick = (ev) => {
        ev.stopPropagation();
        const item = itemsByPath.get(btn.dataset.path);
        if (item) openFileActionMenu(item, listing, body);
      };
    });

    // Multi-selection actions
    const clearSelBtn = $("fm-btn-clear-sel");
    if (clearSelBtn) {
      clearSelBtn.onclick = () => {
        fm.selected.clear();
        renderFileManager(body);
      };
    }
    const dlSelBtn = $("fm-btn-dl-sel");
    if (dlSelBtn) {
      dlSelBtn.onclick = () => {
        const selectedPaths = [...fm.selected];
        if (!selectedPaths.length) return;
        if (selectedPaths.length === 1) {
          const single = itemsByPath.get(selectedPaths[0]);
          if (single && !single.is_dir) {
            triggerFileDownload(single.path, single.name);
            return;
          }
        }
        downloadPathsAsZip(selectedPaths);
      };
    }
    const zipBtn = $("fm-btn-zip");
    if (zipBtn) {
      zipBtn.onclick = () => downloadPathsAsZip([...fm.selected]);
    }
    const copySelBtn = $("fm-btn-copy-sel");
    if (copySelBtn) {
      copySelBtn.onclick = () => {
        fm.clipboard = { mode: "copy", paths: [...fm.selected] };
        toast(`Copied ${fm.selected.size} item(s). Open destination & click Paste.`);
        renderFileManager(body);
      };
    }
    const moveSelBtn = $("fm-btn-move-sel");
    if (moveSelBtn) {
      moveSelBtn.onclick = () => {
        fm.clipboard = { mode: "move", paths: [...fm.selected] };
        toast(`Cut ${fm.selected.size} item(s). Open destination & click Paste.`);
        renderFileManager(body);
      };
    }
    const delSelBtn = $("fm-btn-del-sel");
    if (delSelBtn) {
      delSelBtn.onclick = async () => {
        if (!confirm(`Delete ${fm.selected.size} selected item(s)?`)) return;
        try {
          for (const p of [...fm.selected]) {
            await api("/api/files/delete", {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ path: p }),
            });
          }
          fm.selected.clear();
          toast("Deleted selected items");
          renderFileManager(body);
        } catch (err) {
          toast(err.message);
        }
      };
    }
  }

  function triggerFileDownload(filePath, fileName) {
    const a = document.createElement("a");
    a.href = `/api/files/raw?path=${encodeURIComponent(filePath)}&download=1`;
    a.download = fileName || filePath.split(/[\\/]/).pop() || "download";
    document.body.appendChild(a);
    a.click();
    a.remove();
  }

  async function downloadPathsAsZip(paths) {
    try {
      toast("Creating ZIP archive...");
      const res = await fetch("/api/files/zip", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ paths }),
      });
      if (!res.ok) {
        const err = await res.json().catch(() => ({}));
        throw new Error(err.error || `HTTP ${res.status}`);
      }
      const blob = await res.blob();
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = paths.length === 1 ? `${paths[0].split(/[\\/]/).pop() || "archive"}.zip` : "files.zip";
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(url), 5000);
    } catch (err) {
      toast(`ZIP failed: ${err.message}`);
    }
  }

  async function openFilePreview(item, fmBody) {
    $("info-modal-title").textContent = `${fileIcon(item)} ${item.name}`;
    const mBody = $("info-modal-body");
    const rawUrl = `/api/files/raw?path=${encodeURIComponent(item.path)}`;
    const dlUrl = `${rawUrl}&download=1`;

    if (item.kind === "image") {
      mBody.innerHTML = `
        <div class="fm-media-preview">
          <img src="${rawUrl}" alt="${esc(item.name)}" />
          <div style="display:flex;gap:8px;flex-wrap:wrap;">
            <a class="pill-btn" href="${dlUrl}" download="${esc(item.name)}">⬇ Download</a>
            <button id="fm-prev-send" class="pill-btn">✈ Send to Chat</button>
          </div>
        </div>
      `;
    } else if (item.kind === "video") {
      mBody.innerHTML = `
        <div class="fm-media-preview">
          <video controls playsinline src="${rawUrl}"></video>
          <div style="display:flex;gap:8px;flex-wrap:wrap;">
            <a class="pill-btn" href="${dlUrl}" download="${esc(item.name)}">⬇ Download</a>
            <button id="fm-prev-send" class="pill-btn">✈ Send to Chat</button>
          </div>
        </div>
      `;
    } else if (item.kind === "audio") {
      mBody.innerHTML = `
        <div class="fm-media-preview">
          <audio controls style="width:100%;" src="${rawUrl}"></audio>
          <div style="display:flex;gap:8px;flex-wrap:wrap;">
            <a class="pill-btn" href="${dlUrl}" download="${esc(item.name)}">⬇ Download</a>
            <button id="fm-prev-send" class="pill-btn">✈ Send to Chat</button>
          </div>
        </div>
      `;
    } else if (item.kind === "pdf") {
      mBody.innerHTML = `
        <div class="fm-media-preview">
          <iframe src="${rawUrl}"></iframe>
          <div style="display:flex;gap:8px;flex-wrap:wrap;">
            <a class="pill-btn" href="${dlUrl}" download="${esc(item.name)}">⬇ Download</a>
            <button id="fm-prev-send" class="pill-btn">✈ Send to Chat</button>
          </div>
        </div>
      `;
    } else {
      mBody.innerHTML = `<div class="muted">Loading preview...</div>`;
      $("info-modal").classList.remove("hidden");
      try {
        const res = await api(`/api/files/read?path=${encodeURIComponent(item.path)}`);
        mBody.innerHTML = `
          <div class="muted">${esc(res.path)} · ${esc(res.size_human)}</div>
          <textarea id="fm-text-editor" class="fm-editor-area" ${res.writable ? "" : "readonly"}></textarea>
          <div style="display:flex;gap:8px;flex-wrap:wrap;">
            ${res.writable ? `<button id="fm-btn-save-text" class="primary-btn">Save File</button>` : ""}
            <a class="pill-btn" href="${dlUrl}" download="${esc(item.name)}">⬇ Download</a>
            <button id="fm-prev-send" class="pill-btn">✈ Send to Chat</button>
          </div>
        `;
        $("fm-text-editor").value = res.content;
        const saveBtn = $("fm-btn-save-text");
        if (saveBtn) {
          saveBtn.onclick = async () => {
            try {
              await api("/api/files/write", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ path: item.path, content: $("fm-text-editor").value }),
              });
              toast("File saved");
              if (fmBody) renderFileManager(fmBody);
            } catch (err) {
              toast(err.message);
            }
          };
        }
      } catch (err) {
        mBody.innerHTML = `
          <div class="muted">File: <code>${esc(item.path)}</code> (${esc(item.size_human)})</div>
          <div class="muted">${esc(err.message)}</div>
          <div style="display:flex;gap:8px;flex-wrap:wrap;margin-top:8px;">
            <a class="pill-btn" href="${dlUrl}" download="${esc(item.name)}">⬇ Download</a>
            <button id="fm-prev-send" class="pill-btn">✈ Send to Chat</button>
          </div>
        `;
      }
    }

    $("info-modal").classList.remove("hidden");
    const sendBtn = $("fm-prev-send");
    if (sendBtn) sendBtn.onclick = () => openSendToChatPicker(item);
  }

  function openSendToChatPicker(item) {
    $("info-modal-title").textContent = `✈ Send "${item.name}" to Chat`;
    const mBody = $("info-modal-body");
    const chats = state.chats || [];
    const options = chats
      .map((c) => `<option value="${c.peer_id}" ${c.peer_id === state.activePeerId ? "selected" : ""}>${esc(c.label)} (${c.peer_id})</option>`)
      .join("");
    mBody.innerHTML = `
      <div class="muted">Path: <code>${esc(item.path)}</code></div>
      <select id="fm-send-peer" class="fm-select" style="width:100%;padding:9px 12px;">
        ${options || `<option value="">No chats loaded</option>`}
      </select>
      <input id="fm-send-caption" type="text" placeholder="Optional caption..." />
      <button id="fm-btn-confirm-send" class="primary-btn">Send File</button>
    `;
    $("info-modal").classList.remove("hidden");
    $("fm-btn-confirm-send").onclick = async () => {
      const peerVal = $("fm-send-peer").value;
      if (!peerVal) return toast("Select a chat first");
      try {
        await api("/api/files/send-to-chat", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            path: item.path,
            peer_id: Number(peerVal),
            caption: $("fm-send-caption").value,
          }),
        });
        $("info-modal").classList.add("hidden");
        toast("File sent to Telegram chat");
      } catch (err) {
        toast(`Send failed: ${err.message}`);
      }
    };
  }

  function openFileActionMenu(item, listing, fmBody) {
    $("info-modal-title").textContent = `${fileIcon(item)} ${item.name}`;
    const mBody = $("info-modal-body");
    mBody.innerHTML = `
      <div class="muted" style="word-break:break-all;">${esc(item.path)}</div>
      <div class="muted">Type: ${esc(item.kind)} · Size: ${esc(item.size_human)}</div>
      <div style="display:flex;flex-direction:column;gap:8px;margin-top:6px;">
        <button id="fm-act-open" class="row-card" style="cursor:pointer;"><span>${item.is_dir ? "📂 Open Folder" : "👁 Preview / Edit"}</span></button>
        ${!item.is_dir ? `<a class="row-card" href="/api/files/raw?path=${encodeURIComponent(item.path)}&download=1" download="${esc(item.name)}" style="text-decoration:none;color:inherit;"><span>⬇ Download File</span></a>` : ""}
        <button id="fm-act-zip" class="row-card" style="cursor:pointer;"><span>📦 Download as ZIP</span></button>
        ${!item.is_dir ? `<button id="fm-act-send" class="row-card" style="cursor:pointer;"><span>✈ Send to Telegram Chat</span></button>` : ""}
        ${listing?.can_write ? `<button id="fm-act-copy" class="row-card" style="cursor:pointer;"><span>📋 Copy</span></button>` : ""}
        ${listing?.can_write ? `<button id="fm-act-move" class="row-card" style="cursor:pointer;"><span>✂ Move</span></button>` : ""}
        ${listing?.can_write ? `<button id="fm-act-rename" class="row-card" style="cursor:pointer;"><span>✏ Rename</span></button>` : ""}
        <button id="fm-act-copypath" class="row-card" style="cursor:pointer;"><span>🔗 Copy Path</span></button>
        ${listing?.can_delete ? `<button id="fm-act-delete" class="row-card" style="cursor:pointer;color:#ff9b9b;"><span>🗑 Delete</span></button>` : ""}
      </div>
    `;
    $("info-modal").classList.remove("hidden");

    $("fm-act-open").onclick = () => {
      $("info-modal").classList.add("hidden");
      if (item.is_dir) {
        state.fm.cwd = item.path;
        state.fm.selected.clear();
        renderFileManager(fmBody);
      } else {
        openFilePreview(item, fmBody);
      }
    };
    $("fm-act-zip").onclick = () => {
      $("info-modal").classList.add("hidden");
      downloadPathsAsZip([item.path]);
    };
    const sendBtn = $("fm-act-send");
    if (sendBtn) sendBtn.onclick = () => openSendToChatPicker(item);
    const copyBtn = $("fm-act-copy");
    if (copyBtn) {
      copyBtn.onclick = () => {
        state.fm.clipboard = { mode: "copy", paths: [item.path] };
        $("info-modal").classList.add("hidden");
        toast("Copied. Open destination folder & click Paste.");
        renderFileManager(fmBody);
      };
    }
    const moveBtn = $("fm-act-move");
    if (moveBtn) {
      moveBtn.onclick = () => {
        state.fm.clipboard = { mode: "move", paths: [item.path] };
        $("info-modal").classList.add("hidden");
        toast("Ready to move. Open destination folder & click Paste.");
        renderFileManager(fmBody);
      };
    }
    const renameBtn = $("fm-act-rename");
    if (renameBtn) {
      renameBtn.onclick = async () => {
        const nextName = prompt("New name:", item.name);
        if (!nextName || nextName === item.name) return;
        try {
          await api("/api/files/rename", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ path: item.path, new_name: nextName }),
          });
          $("info-modal").classList.add("hidden");
          toast("Renamed");
          renderFileManager(fmBody);
        } catch (err) {
          toast(err.message);
        }
      };
    }
    $("fm-act-copypath").onclick = () => {
      navigator.clipboard?.writeText(item.path).catch(() => {});
      toast("Path copied");
      $("info-modal").classList.add("hidden");
    };
    const delBtn = $("fm-act-delete");
    if (delBtn) {
      delBtn.onclick = async () => {
        if (!confirm(`Delete "${item.name}"?`)) return;
        try {
          await api("/api/files/delete", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ path: item.path }),
          });
          $("info-modal").classList.add("hidden");
          toast("Deleted");
          renderFileManager(fmBody);
        } catch (err) {
          toast(err.message);
        }
      };
    }
  }

  // Event wiring
  function bindEvents() {
    $("composer-form").onsubmit = sendMessage;
    $("btn-cancel-banner").onclick = clearBanner;
    $("btn-clear-attach").onclick = clearPendingFile;
    $("btn-attach").onclick = () => $("file-input").click();
    $("file-input").onchange = (ev) => {
      if (ev.target.files?.[0]) setPendingFile(ev.target.files[0]);
    };
    $("btn-emoji").onclick = () => $("emoji-bar").classList.toggle("hidden");
    $("emoji-bar").onclick = (ev) => {
      if (ev.target.tagName === "SPAN") {
        const inp = $("msg-input");
        inp.value += ev.target.textContent;
        inp.focus();
      }
    };

    const msgInput = $("msg-input");
    msgInput.addEventListener("keydown", (ev) => {
      if (ev.key === "Enter" && !ev.shiftKey) {
        ev.preventDefault();
        $("composer-form").requestSubmit();
      }
    });
    msgInput.addEventListener("input", () => {
      msgInput.style.height = "auto";
      msgInput.style.height = `${Math.min(msgInput.scrollHeight, 140)}px`;
    });
    msgInput.addEventListener("paste", (ev) => {
      const items = ev.clipboardData?.items || [];
      for (const it of items) {
        if (it.kind === "file") {
          const f = it.getAsFile();
          if (f) { setPendingFile(f); break; }
        }
      }
    });

    // Drag & drop onto chat view
    const cv = $("chat-view");
    cv.addEventListener("dragover", (ev) => { ev.preventDefault(); $("drop-overlay").classList.remove("hidden"); });
    cv.addEventListener("dragleave", () => $("drop-overlay").classList.add("hidden"));
    cv.addEventListener("drop", (ev) => {
      ev.preventDefault();
      $("drop-overlay").classList.add("hidden");
      if (ev.dataTransfer?.files?.[0]) setPendingFile(ev.dataTransfer.files[0]);
    });

    $("btn-mobile-back").onclick = () => {
      $("app").classList.remove("chat-open");
      if (history.state?.tgView === "chat") history.back();
    };
    const themes = ["ocean", "aurora", "emerald"];
    const savedTheme = localStorage.getItem("tg_glass_theme");
    if (savedTheme && themes.includes(savedTheme)) {
      document.body.dataset.theme = savedTheme;
    }
    $("btn-theme").onclick = () => {
      const cur = document.body.dataset.theme || "ocean";
      const next = themes[(themes.indexOf(cur) + 1) % themes.length];
      document.body.dataset.theme = next;
      localStorage.setItem("tg_glass_theme", next);
      toast(`Glass theme: ${next}`);
    };
    $("btn-refresh-chats").onclick = () => loadChats(true).then(() => toast("Chats refreshed"));
    $("btn-new-chat").onclick = () => {
      $("info-modal-title").textContent = "Open / New Chat";
      const body = $("info-modal-body");
      body.innerHTML = `
        <p class="muted">Enter a @username, phone number (+...), or numeric user ID.</p>
        <input id="new-chat-q" type="text" placeholder="@username or +1234567890" />
        <button id="btn-open-new" class="primary-btn">Open Chat</button>
      `;
      $("info-modal").classList.remove("hidden");
      $("new-chat-q").focus();
      $("btn-open-new").onclick = async () => {
        try {
          const res = await api("/api/chats/open", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ query: $("new-chat-q").value }),
          });
          $("info-modal").classList.add("hidden");
          await loadChats();
          openChat(res.chat.peer_id);
        } catch (err) {
          toast(err.message);
        }
      };
    };

    $("btn-toggle-topics").onclick = () => {
      state.showTopics = !state.showTopics;
      renderTopics();
    };
    $("btn-close-topics").onclick = () => {
      state.showTopics = false;
      renderTopics();
    };

    $("btn-sync-chat").onclick = async () => {
      if (!state.activePeerId) return;
      toast("Syncing chat history...");
      try {
        const res = await api(`/api/chats/${state.activePeerId}/sync`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ limit: 80, topic_id: state.activeTopicId }),
        });
        toast(`Synced ${res.synced} message(s)`);
        delete state.chatCache[cacheKey(state.activePeerId, state.activeTopicId)];
        openChat(state.activePeerId, null, state.activeTopicId);
      } catch (err) {
        toast(`Sync failed: ${err.message}`);
      }
    };

    $("btn-export-chat").onclick = () => {
      if (!state.activePeerId) return;
      window.open(`/api/chats/${state.activePeerId}/export?format=html`, "_blank");
    };

    $("btn-mute-chat").onclick = async () => {
      if (!state.activePeerId || !state.activePeer) return;
      const next = !state.activePeer.is_ignored;
      await api(`/api/chats/${state.activePeerId}/ignore`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ ignored: next }),
      });
      state.activePeer.is_ignored = next;
      $("btn-mute-chat").textContent = next ? "Unmute" : "Mute";
      $("btn-mute-chat").classList.toggle("active", next);
      toast(next ? "Chat muted from archive & alerts" : "Chat unmuted");
      loadChats();
    };

    // Mobile overflow header menu
    $("btn-chat-more").onclick = (ev) => {
      ev.stopPropagation();
      $("chat-more-menu").classList.toggle("hidden");
    };
    $("m-sync-chat").onclick = () => {
      $("chat-more-menu").classList.add("hidden");
      $("btn-sync-chat").click();
    };
    $("m-export-chat").onclick = () => {
      $("chat-more-menu").classList.add("hidden");
      $("btn-export-chat").click();
    };
    $("m-mute-chat").onclick = () => {
      $("chat-more-menu").classList.add("hidden");
      $("btn-mute-chat").click();
    };
    document.addEventListener("click", (ev) => {
      if (!ev.target.closest("#chat-more-menu, #btn-chat-more")) {
        $("chat-more-menu")?.classList.add("hidden");
      }
      if (!ev.target.closest("#sidebar-more-menu, #btn-sidebar-more")) {
        $("sidebar-more-menu")?.classList.add("hidden");
      }
      if (!ev.target.closest(".msg-row")) {
        document.querySelectorAll(".msg-row.actions-open").forEach((r) => r.classList.remove("actions-open"));
      }
    });

    // Mobile sidebar overflow menu
    const sbMoreBtn = $("btn-sidebar-more");
    if (sbMoreBtn) {
      sbMoreBtn.onclick = (ev) => {
        ev.stopPropagation();
        $("sidebar-more-menu").classList.toggle("hidden");
      };
      $("sm-theme").onclick = () => {
        $("sidebar-more-menu").classList.add("hidden");
        $("btn-theme").click();
      };
      $("sm-files").onclick = () => {
        $("sidebar-more-menu").classList.add("hidden");
        $("btn-file-manager").click();
      };
      $("sm-device").onclick = () => {
        $("sidebar-more-menu").classList.add("hidden");
        $("btn-device-info").click();
      };
      $("sm-tools").onclick = () => {
        $("sidebar-more-menu").classList.add("hidden");
        $("btn-open-tools").click();
      };
      $("sm-logout").onclick = () => {
        $("sidebar-more-menu").classList.add("hidden");
        $("btn-logout").click();
      };
    }

    // Mobile left-edge swipe right inside chat to return to chat list
    let touchStartX = 0;
    let touchStartY = 0;
    $("chat-view").addEventListener("touchstart", (ev) => {
      const t = ev.touches?.[0];
      if (!t) return;
      touchStartX = t.clientX;
      touchStartY = t.clientY;
    }, { passive: true });
    $("chat-view").addEventListener("touchend", (ev) => {
      if (window.innerWidth > 760) return;
      const t = ev.changedTouches?.[0];
      if (!t) return;
      const dx = t.clientX - touchStartX;
      const dy = Math.abs(t.clientY - touchStartY);
      if (touchStartX <= 42 && dx > 72 && dy < 55) {
        $("btn-mobile-back").click();
      }
    }, { passive: true });

    // Hardware/browser Back button support on mobile
    window.addEventListener("popstate", () => {
      if (!$("lightbox").classList.contains("hidden")) {
        $("lightbox").classList.add("hidden");
      } else if (!$("info-modal").classList.contains("hidden")) {
        $("info-modal").classList.add("hidden");
      } else if (!$("tools-modal").classList.contains("hidden")) {
        $("tools-modal").classList.add("hidden");
        syncMobileNav();
      } else if ($("app").classList.contains("chat-open")) {
        $("app").classList.remove("chat-open");
      }
    });

    $("btn-load-older").onclick = async () => {
      if (!state.activePeerId || !state.messages.length) return;
      const oldest = state.messages[0].msg_id;
      const tq = state.activeTopicId !== null ? `&topic_id=${state.activeTopicId}` : "";
      const data = await api(`/api/chats/${state.activePeerId}/messages?limit=50&before_id=${oldest}&sync=1${tq}`);
      const older = data.messages || [];
      state.hasMore = !!data.has_more;
      if (!older.length) {
        state.hasMore = false;
        renderMessages(false);
        return;
      }
      const sc = $("messages-scroll");
      const prevH = sc.scrollHeight;
      const seen = new Set(state.messages.map((x) => x.msg_id));
      state.messages = [...older.filter((x) => !seen.has(x.msg_id)), ...state.messages];
      renderMessages(false);
      sc.scrollTop = sc.scrollHeight - prevH;
    };

    function syncMobileNav(override = null) {
      let active = override;
      if (!active) {
        if (!$("tools-modal").classList.contains("hidden")) {
          if (currentTool === "files") active = "files";
          else if (currentTool === "device") active = "device";
          else active = "tools";
        } else {
          active = state.tab === "chats" ? "chats" : "archive";
        }
      }
      document.querySelectorAll(".mnav-btn").forEach((b) => {
        b.classList.toggle("active", b.dataset.mnav === active);
      });
    }

    function switchSidebarTab(tabName) {
      state.tab = tabName;
      document.querySelectorAll(".tab-btn").forEach((x) => x.classList.toggle("active", x.dataset.tab === tabName));
      $("chat-filters").classList.toggle("hidden", state.tab !== "chats");
      if (state.tab === "chats") renderChats();
      else loadSidebarFeed(state.tab);
      syncMobileNav();
    }

    // Tabs
    document.querySelectorAll(".tab-btn").forEach((b) => {
      b.onclick = () => switchSidebarTab(b.dataset.tab);
    });

    // Mobile Bottom Navigation Bar
    document.querySelectorAll(".mnav-btn").forEach((b) => {
      b.onclick = () => {
        const dest = b.dataset.mnav;
        if (dest === "chats") {
          $("tools-modal").classList.add("hidden");
          $("app").classList.remove("chat-open");
          switchSidebarTab("chats");
        } else if (dest === "archive") {
          $("tools-modal").classList.add("hidden");
          $("app").classList.remove("chat-open");
          const order = ["deleted", "vo", "edits"];
          const nextTab = state.tab === "chats" ? "deleted" : order[(order.indexOf(state.tab) + 1) % order.length];
          switchSidebarTab(nextTab);
        } else if (dest === "files") {
          $("btn-file-manager").click();
        } else if (dest === "device") {
          $("btn-device-info").click();
        } else if (dest === "tools") {
          const fallbackTool = (currentTool === "files" || currentTool === "device") ? "extract" : currentTool;
          openToolsModal(fallbackTool);
        }
      };
    });

    // Chat type filter chips (All / DMs / Groups / Channels)
    document.querySelectorAll(".filter-chip").forEach((c) => {
      c.onclick = () => {
        state.chatFilter = c.dataset.filter;
        document.querySelectorAll(".filter-chip").forEach((x) => x.classList.toggle("active", x === c));
        renderChats();
      };
    });

    // Search
    $("global-search").addEventListener("input", () => {
      if (state.tab === "chats") renderChats();
    });
    $("global-search").addEventListener("keydown", (ev) => {
      if (ev.key === "Enter") {
        const q = $("global-search").value.trim();
        if (q) runArchiveSearch(q);
      }
    });

    function openToolsModal(toolName) {
      const wasOpen = !$("tools-modal").classList.contains("hidden");
      $("tools-modal").classList.remove("hidden");
      if (!wasOpen && window.innerWidth <= 760 && window.history?.pushState) {
        history.pushState({ tgView: "tools" }, "");
      }
      renderTool(toolName).then(() => syncMobileNav());
    }

    // Modals
    $("btn-file-manager").onclick = () => openToolsModal("files");
    $("btn-device-info").onclick = () => openToolsModal("device");
    $("btn-open-tools").onclick = () => openToolsModal(currentTool);
    $("btn-close-tools").onclick = () => {
      $("tools-modal").classList.add("hidden");
      syncMobileNav();
    };
    $("btn-close-info").onclick = () => $("info-modal").classList.add("hidden");
    document.querySelectorAll(".tool-tab").forEach((b) => {
      b.onclick = () => renderTool(b.dataset.tool).then(() => syncMobileNav());
    });
    document.querySelectorAll(".modal-backdrop").forEach((bd) => {
      bd.onclick = () => {
        if (bd.classList.contains("auth-lock-backdrop")) return;
        bd.closest(".modal").classList.add("hidden");
        syncMobileNav();
      };
    });
    document.addEventListener("keydown", (ev) => {
      if (ev.key === "Escape") {
        if (!$("lightbox").classList.contains("hidden")) {
          $("lightbox").classList.add("hidden");
        } else if (!$("info-modal").classList.contains("hidden")) {
          $("info-modal").classList.add("hidden");
        } else {
          $("tools-modal").classList.add("hidden");
        }
      }
    });

    $("btn-logout").onclick = async () => {
      await fetch("/api/logout", { method: "POST" });
      if (state.sse) {
        state.sse.close();
        state.sse = null;
      }
      state.chats = [];
      state.messages = [];
      state.chatCache = {};
      state.topicsCache = {};
      state.activePeerId = null;
      $("sidebar-list").innerHTML = "";
      $("messages-list").innerHTML = "";
      $("chat-view").classList.add("hidden");
      $("empty-state").classList.remove("hidden");
      await init();
    };

    $("auth-form").onsubmit = async (ev) => {
      ev.preventDefault();
      $("auth-error").classList.add("hidden");
      const isTokenMode = !$("auth-token-fields").classList.contains("hidden");
      const payload = isTokenMode
        ? { token: $("auth-token-input").value }
        : { username: $("auth-user-input").value, password: $("auth-pass-input").value };
      try {
        const res = await fetch("/api/auth", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
          $("auth-error").textContent = data.error || "Login failed";
          $("auth-error").classList.remove("hidden");
          return;
        }
        $("auth-pass-input").value = "";
        $("auth-token-input").value = "";
        $("auth-modal").classList.add("hidden");
        init();
      } catch (err) {
        $("auth-error").textContent = err.message || "Network error";
        $("auth-error").classList.remove("hidden");
      }
    };
  }

  function showAuthModal(mode = "credentials") {
    const tokenMode = mode === "token";
    $("auth-creds-fields").classList.toggle("hidden", tokenMode);
    $("auth-token-fields").classList.toggle("hidden", !tokenMode);
    $("auth-error").classList.add("hidden");
    $("auth-modal").classList.remove("hidden");
    setTimeout(() => {
      (tokenMode ? $("auth-token-input") : $("auth-user-input")).focus();
    }, 30);
  }

  async function init() {
    try {
      const stRes = await fetch("/api/auth/status");
      const st = await stRes.json();
      $("btn-logout").classList.toggle("hidden", !st.auth_enabled);
      $("sm-logout")?.classList.toggle("hidden", !st.auth_enabled);
      if (!st.authenticated) {
        showAuthModal(st.mode || "credentials");
        return;
      }
      await loadMe();
      await loadChats();
      connectSSE();
    } catch (err) {
      if (err.message !== "Unauthorized") toast(`Init error: ${err.message}`);
    }
  }

  bindEvents();
  init();
})();
