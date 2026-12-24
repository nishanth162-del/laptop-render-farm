"use strict";
const $ = id => document.getElementById(id);
let state = null, timer = null, uploading = false;

// ------------------------------------------------------------------ helpers

function make(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [name, value] of Object.entries(props)) {
    if (name.startsWith("on")) node.addEventListener(name.slice(2), value);
    else if (name in node) node[name] = value;
    else node.setAttribute(name, value);
  }
  node.append(...children.filter(c => c !== null && c !== undefined && c !== false));
  return node;
}

function time(seconds) {
  if (seconds < 60) return `${Math.max(1, Math.round(seconds))} s`;
  const minutes = Math.round(seconds / 60);
  if (minutes < 60) return `${minutes} min`;
  return `${Math.floor(minutes / 60)} h ${minutes % 60} min`;
}

const frames = n => `${n} ${n === 1 ? "frame" : "frames"}`;

async function ask(path, data) {
  const answer = await fetch("/api/" + path, data === undefined ? {} :
    { method: "POST", headers: { "X-Farm": "1", "Content-Type": "application/json" }, body: JSON.stringify(data) });
  const result = await answer.json();
  if (answer.status === 401) { showLogin(); throw new Error("signed out"); }
  if (!answer.ok) throw new Error(result.error);
  return result;
}

async function act(path, data = {}) {
  try { await ask(path, data); } catch (problem) { if (problem.message !== "signed out") alert(problem.message); }
  refresh();
}

// ------------------------------------------------------------------- sign in

function showLogin() {
  clearTimeout(timer);
  $("farm").hidden = true;
  $("login").hidden = false;
  $("password").focus();
}

$("login-form").addEventListener("submit", async event => {
  event.preventDefault();
  try {
    await ask("login", { password: $("password").value });
    $("login-error").textContent = $("password").value = "";
    refresh();
  } catch (problem) { $("login-error").textContent = problem.message; }
});

// ------------------------------------------------------------------- renders

const STATES = {
  checking: "Checking the project", held: "Needs a look", queued: "In line", paused: "Paused",
  joining: "Joining the frames into a video", done: "Finished", failed: "Some frames failed", broken: "Cannot render",
};

function jobView(job) {
  const base = `jobs/${job.id}/`;
  const button = (text, action, kind = "") =>
    make("button", { type: "button", className: kind, onclick: () => act(base + action) }, text);
  let status = STATES[job.state];
  if (job.state === "queued" && job.helpers) status = `Rendering on ${job.helpers} ${job.helpers === 1 ? "laptop" : "laptops"}`;
  const facts = [status];
  if (job.total) facts.push(`${job.done} of ${frames(job.total)}`);
  if (job.left) facts.push(`about ${time(job.left)} left`);
  const shares = Object.entries(job.shares).sort((a, b) => b[1] - a[1]).map(([n, c]) => `${n} ${c}`).join(", ");

  const buttons = make("div", { className: "row wide" });
  if (job.state === "held") buttons.append(button("Render anyway", "start", "main"));
  if (job.state === "paused") buttons.append(button("Continue", "resume", "main"));
  if (job.state === "queued") buttons.append(button("Pause", "pause"));
  if (job.state === "failed" || (job.state === "queued" && job.problem)) buttons.append(button("Try again", "retry", "main"));
  if (job.video) buttons.append(make("a", { className: "button main", href: `/api/${base}video?download` }, "Download video"));
  if (!job.video && job.done && (job.state === "failed" || job.state === "done")) buttons.append(button("Make the video", "video"));
  if (job.done) buttons.append(make("a", { className: "button", href: `/api/${base}frames.zip` }, "Download frames"));
  buttons.append(make("button", { type: "button", onclick: () => {
    if (confirm(`Delete "${job.name}" with its frames and video?`)) act(base + "delete");
  } }, "Delete"));

  const failed = Object.keys(job.failed);
  return make("article", { className: "panel job" },
    make("div", {},
      make("h3", {}, job.name),
      make("p", { className: "quiet" }, facts.join(" · ")),
      job.stuck && make("p", {}, job.stuck),
      shares && make("p", { className: "quiet" }, make("small", {}, `Frames by laptop: ${shares}`))),
    job.latest !== null && !job.video
      ? make("img", { src: `/api/${base}frame/${job.latest}`, alt: `Frame ${job.latest}`, loading: "lazy" }) : null,
    job.total ? make("progress", { className: "wide", max: job.total, value: job.done, "aria-label": "Frames finished" }) : null,
    ...job.warnings.filter(() => job.state === "held").map(w => make("p", { className: "notice wide" }, w)),
    job.error && make("p", { className: "bad wide" }, job.error),
    failed.length ? make("p", { className: "bad wide" }, `Failed frames: ${failed.slice(0, 20).join(", ")}${failed.length > 20 ? "…" : ""}`) : null,
    job.problem && make("p", { className: "notice wide" }, `Last problem: ${job.problem}`),
    job.video && make("video", { className: "wide", src: `/api/${base}video`, controls: true, preload: "metadata" }),
    buttons);
}

// ------------------------------------------------------------------- laptops

function laptopView(laptop) {
  const save = change => act(`laptops/${laptop.id}/settings`, change);
  let status = laptop.why;
  if (laptop.task) {
    const t = laptop.task;
    status = `${t.job}, frame ${t.frame}: ${t.phase.toLowerCase()}, ${time(t.seconds)}`;
  } else if (laptop.usable) status = "Free, waiting for work";
  const about = [laptop.card.names.join(", ") || "No supported graphics card, uses the processor",
    `Blender ${laptop.blenders.join(", ")}`, laptop.system];
  if (laptop.frames) about.push(`${frames(laptop.frames)}, ${time(laptop.seconds / laptop.frames)} each`);
  const s = laptop.settings;
  const mode = make("select", { onchange: e => save({ mode: e.target.value }) },
    ...[["idle", "When not in use"], ["always", "Always"], ["paused", "Never"]].map(([value, text]) =>
      make("option", { value, selected: s.mode === value }, text)));
  const tick = (name, text) => make("label", { className: "tick" },
    make("input", { type: "checkbox", checked: s[name], onchange: e => save({ [name]: e.target.checked }) }), text);
  return make("article", { className: "panel laptop" + (laptop.online ? "" : " away") },
    make("div", {}, make("h3", {}, laptop.name), make("p", {}, status),
      make("p", { className: "quiet" }, make("small", {}, about.join(" · ")))),
    make("div", { className: "controls" },
      make("label", {}, "Render", mode),
      s.mode === "idle" && make("label", {}, "After minutes unused",
        make("input", { type: "number", min: 1, max: 240, value: s.idle_minutes, onchange: e => save({ idle_minutes: Number(e.target.value) }) })),
      tick("battery", "On battery too"), tick("cpu_only", "Processor only"),
      !laptop.online && make("button", { type: "button", onclick: () => act(`laptops/${laptop.id}/remove`) }, "Remove")));
}

// ---------------------------------------------------------------- refreshing

// Rebuild a card only when it changed, and never while someone is using it.
function fill(box, items, view, empty) {
  if (!items.length) {
    if (box.dataset.empty !== "1") { box.replaceChildren(make("p", { className: "quiet" }, empty)); box.dataset.empty = "1"; }
    return;
  }
  if (box.dataset.empty === "1") { box.replaceChildren(); box.dataset.empty = ""; }
  const old = new Map([...box.children].map(c => [c.dataset.id, c]));
  items.forEach((item, place) => {
    const text = JSON.stringify(item), id = String(item.id);
    let card = old.get(id);
    old.delete(id);
    const inUse = card && card.contains(document.activeElement) && /^(SELECT|INPUT|VIDEO)$/.test(document.activeElement.tagName);
    const playing = card && [...card.querySelectorAll("video")].some(v => !v.paused);
    if (!card || (card.made !== text && !inUse && !playing)) {
      const fresh = view(item);
      fresh.dataset.id = id;
      fresh.made = text;
      if (card) card.replaceWith(fresh);
      card = fresh;
    }
    if (box.children[place] !== card) box.insertBefore(card, box.children[place] || null);
  });
  old.forEach(card => card.remove());
}

async function refresh() {
  clearTimeout(timer);
  try {
    state = await ask("state");
    $("offline").hidden = true;
  } catch (problem) {
    if (problem.message === "signed out") return;
    $("offline").hidden = false;
    timer = setTimeout(refresh, 3000);
    return;
  }
  $("login").hidden = true;
  $("farm").hidden = false;
  const online = state.laptops.filter(l => l.online), busy = online.filter(l => l.task);
  $("summary").textContent = `${online.length} of ${state.laptops.length} laptops connected, ${busy.length} rendering. `
    + `${Math.floor(state.free_disk / 1e9)} GB free on this disk.`;
  $("scripts-field").hidden = !state.local;
  $("blender-field").hidden = state.blenders.length < 2;
  const pick = document.querySelector("[name=blender]");
  if (pick.options.length !== state.blenders.length)
    pick.replaceChildren(...state.blenders.map(v => make("option", { value: v, selected: v === state.newest }, v)));
  fill($("jobs"), state.jobs, jobView, "Nothing yet. Add a project above.");
  fill($("laptops"), state.laptops, laptopView, "No laptops yet. Press Add a laptop. This computer can be one too.");
  timer = setTimeout(refresh, 2000);
}

// ---------------------------------------------------------------- new render

$("file").addEventListener("change", () => {
  const file = $("file").files[0];
  $("file-name").textContent = file ? file.name : "Choose a .blend file, or drop it here";
});
for (const name of ["dragover", "dragleave", "drop"])
  $("drop").addEventListener(name, () => $("drop").classList.toggle("over", name === "dragover"));

$("new-form").addEventListener("submit", event => {
  event.preventDefault();
  const form = event.target, file = $("file").files[0];
  if (!file || uploading) return;
  const query = new URLSearchParams({ name: file.name });
  for (const name of ["start", "end", "percent", "samples", "blender"]) if (form.elements[name].value) query.set(name, form.elements[name].value);
  if (form.elements.scripts.checked) query.set("scripts", "1");
  const send = new XMLHttpRequest();
  const finish = text => { uploading = false; form.querySelector(".main").disabled = false; $("upload-note").textContent = text; };
  send.open("POST", "/api/jobs?" + query);
  send.setRequestHeader("X-Farm", "1");
  send.upload.onprogress = e => { $("upload-note").textContent = `Copying: ${Math.floor(100 * e.loaded / e.total)}%`; };
  send.onerror = () => finish("The copy was cut off. Is the manager still running?");
  send.onload = () => {
    if (send.status === 200) {
      form.reset();
      $("file").dispatchEvent(new Event("change"));
      finish("Added. It is being checked now.");
      refresh();
    } else {
      let text = "That did not work.";
      try { text = JSON.parse(send.responseText).error; } catch { /* keep the plain text */ }
      finish(text);
    }
  };
  uploading = true;
  form.querySelector(".main").disabled = true;
  send.send(file);
});

// ------------------------------------------------------------- add a laptop

$("add-laptop").addEventListener("click", async () => {
  const join = await ask("join");
  $("join-blender").textContent = state.blenders.join(" or ");
  $("join-url").textContent = "http://" + join.address;
  $("join-address").textContent = join.address;
  $("join-password").textContent = join.password;
  $("join-key").textContent = join.key;
  $("join").showModal();
});

refresh();
