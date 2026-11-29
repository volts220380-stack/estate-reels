// Free music library: searches Openverse (openverse.org, no API key) for tracks
// licensed for commercial use, previews them and hands the chosen one to the studio.
"use strict";

const MusicLibrary = (() => {
  const API = "https://api.openverse.org/v1/audio/";
  // Hosts known to send CORS headers, so the browser may read the file for mixing.
  const SOURCES = "jamendo,freesound,wikimedia_audio";
  const MOODS = [
    ["cinematic", "Кинематограф"],
    ["ambient", "Эмбиент"],
    ["piano", "Пианино"],
    ["acoustic guitar", "Гитара"],
    ["upbeat", "Бодрая"],
    ["chill lounge", "Лаунж"],
    ["corporate", "Деловая"],
  ];
  const LICENSE_NAMES = { cc0: "CC0 (без указания автора)", pdm: "Public Domain", by: "CC BY", "by-sa": "CC BY-SA" };

  const fmt = (ms) => {
    const s = Math.round((ms || 0) / 1000);
    return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
  };
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

  function attribution(t) {
    if (t.license === "cc0" || t.license === "pdm") return "";
    const lic = `${(LICENSE_NAMES[t.license] || t.license.toUpperCase())} ${t.license_version || ""}`.trim();
    return `Музыка: «${t.title}» — ${t.creator || "неизвестный автор"} (${t.foreign_landing_url || t.url}), лицензия ${lic}`;
  }

  async function search(query, page = 1) {
    const params = new URLSearchParams({
      q: query, license_type: "commercial", category: "music", source: SOURCES,
      page_size: "20", page: String(page), mature: "false",
    });
    const r = await fetch(`${API}?${params}`);
    if (r.status === 429) throw new Error("Openverse временно ограничил число запросов. Подождите минуту.");
    if (!r.ok) throw new Error(`Openverse ответил ошибкой ${r.status}`);
    const data = await r.json();
    return (data.results || []).filter((t) => t.url && (!t.duration || t.duration >= 25000));
  }

  async function download(t) {
    let r;
    try {
      r = await fetch(t.url, { mode: "cors" });
    } catch {
      throw new Error("Сайт автора не разрешает скачать этот трек из браузера. Выберите другой.");
    }
    if (!r.ok) throw new Error(`Не удалось скачать трек (ошибка ${r.status}). Выберите другой.`);
    const blob = await r.blob();
    if (blob.size > 40 * 1024 * 1024) throw new Error("Трек слишком большой, выберите другой.");
    return new File([blob], `${t.title || "music"}.${t.filetype || "mp3"}`, { type: blob.type || "audio/mpeg" });
  }

  /** Mounts the library UI into `root`; calls onPick({file, title, attribution}). */
  function mount(root, onPick) {
    root.innerHTML = `
      <div class="ml-moods">${MOODS.map(([q, l]) => `<button type="button" class="ml-chip" data-q="${q}">${l}</button>`).join("")}</div>
      <form class="ml-search"><input type="text" placeholder="Поиск: piano, calm, jazz…" aria-label="Поиск музыки"><button class="ghost" type="submit">Найти</button></form>
      <div class="ml-status muted"></div>
      <div class="ml-list"></div>
      <button type="button" class="ghost ml-more" hidden>Ещё треки</button>
      <div class="muted ml-note">Каталог <a href="https://openverse.org" target="_blank" rel="noopener">Openverse</a>, только треки, разрешённые для коммерческого использования.</div>`;
    const status = root.querySelector(".ml-status");
    const list = root.querySelector(".ml-list");
    const more = root.querySelector(".ml-more");
    const input = root.querySelector("input");
    const player = new Audio();
    player.preload = "none";
    let playingBtn = null, query = "", page = 1;

    const stop = () => {
      player.pause();
      if (playingBtn) playingBtn.textContent = "▶";
      playingBtn = null;
    };
    player.onended = stop;

    async function run(q, append = false) {
      query = q; page = append ? page + 1 : 1;
      if (!append) { list.innerHTML = ""; stop(); }
      status.textContent = "Ищу…"; more.hidden = true;
      root.querySelectorAll(".ml-chip").forEach((c) => c.classList.toggle("on", c.dataset.q === q));
      try {
        const tracks = await search(q, page);
        status.textContent = tracks.length || append ? "" : "Ничего не найдено, попробуйте другое слово (лучше по-английски).";
        for (const t of tracks) list.appendChild(row(t));
        more.hidden = tracks.length < 10;
      } catch (e) {
        status.textContent = e.message;
      }
    }

    function row(t) {
      const el = document.createElement("div");
      el.className = "ml-row";
      el.innerHTML = `<button type="button" class="ml-play" title="Прослушать">▶</button>
        <div class="ml-info"><div class="ml-title">${esc(t.title || "Без названия")}</div>
        <div class="muted">${esc(t.creator || "")} · ${fmt(t.duration)} · ${esc((t.license || "").toUpperCase())}</div></div>
        <button type="button" class="ghost ml-pick">Выбрать</button>`;
      const play = el.querySelector(".ml-play");
      play.onclick = () => {
        if (playingBtn === play) return stop();
        stop();
        player.src = t.url;
        player.play().then(() => { play.textContent = "❚❚"; playingBtn = play; })
          .catch(() => { status.textContent = "Не удалось воспроизвести этот трек."; });
      };
      const pick = el.querySelector(".ml-pick");
      pick.onclick = async () => {
        stop();
        pick.disabled = true; pick.textContent = "Скачиваю…";
        try {
          const file = await download(t);
          onPick({ file, title: `${t.title || "Трек"} — ${t.creator || ""}`.replace(/ — $/, ""), attribution: attribution(t) });
          status.textContent = "";
        } catch (e) {
          status.textContent = e.message;
        } finally {
          pick.disabled = false; pick.textContent = "Выбрать";
        }
      };
      return el;
    }

    root.querySelectorAll(".ml-chip").forEach((c) => (c.onclick = () => run(c.dataset.q)));
    root.querySelector("form").onsubmit = (e) => { e.preventDefault(); if (input.value.trim()) run(input.value.trim()); };
    more.onclick = () => run(query, true);
    return { stop, open: () => { if (!list.children.length) run(MOODS[0][0]); } };
  }

  return { mount };
})();
